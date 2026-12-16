"""Build-only acquisition of exact stable-Alpine external APK/source evidence.

No package installation, recipe execution or target execution. The original
runtime capture must precede builder-only package additions. The delivered graph
is reauthenticated offline by verify_alpine_external_sources before success, but
neither tool grants aggregate runtime source, license or advisory clearance.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from alpine_repository_policy import REPOSITORIES, validate_repositories
from alpine_source_inputs import (
    InputError,
    bind_apk_control,
    bind_git_recipe,
    recipe_tree,
    require,
)
from alpine_source_inventory import source_plan
from build_native_runtime import retry_transport
from verify_alpine_external_sources import (
    KEYS,
    OWNED_PENDING,
    index_rows,
    read_json,
    sha256,
    verify,
    verify_signature,
)

GIT_ORIGIN = "https://github.com/alpinelinux/aports"
DISTFILES = "https://distfiles.alpinelinux.org/distfiles/v3.24/"
# enhancedchannelmanager-rxnn5: Alpine ships a v3.24 package update before its
# tarball reaches distfiles/v3.24. When (and only when) that primary URL answers
# HTTP 404 and no checksum-matching pin exists, the SAME filename is fetched
# from Alpine's edge distfiles directory. It is accepted only if its SHA512
# equals the APKBUILD sha512sums row, the same check every route passes.
# Never another version or filename. 410 is not included: the distfiles host
# has never been seen to send it, and every non-404 status may be an outage,
# block or authentication change rather than "not mirrored yet".
EDGE_DISTFILES = "https://distfiles.alpinelinux.org/distfiles/edge/"
FALLBACK_STATUS = 404
# enhancedchannelmanager-zazmk.8 (Policy: reverses the "no general fallback
# to APKBUILD source URLs" choice recorded with the dbus pin, d9c6eb83c): when distfiles/v3.24 AND distfiles/edge both answer 404 and no
# checksum-matching pin exists, the URL that the signed recipe's own source=
# names for that exact filename is fetched (``recipe_source_url``). The host
# is therefore the one Alpine's recipe names, read from the APKBUILD bytes
# bound to the signed-index commit; HTTPS only, no credentials, default port.
# Accepted only if its SHA512 equals the same recipe's sha512sums row.
# Hand-pinned upstream-project routes, for sources no Alpine distfiles branch
# carries. A pin whose sha512 matches the recipe row takes precedence over
# both fallbacks; pins for distfiles/edge are redundant with it and not kept.
UPSTREAM_ROUTES = {
    # The APKBUILD source= URL; distfiles v3.24 lacks 1.16.6 (aports
    # 3.24-stable main/dbus 1.16.6-r0).
    ("dbus", "dbus-1.16.6.tar.xz"): {
        "sha512": "9cba4fa22f58736e2c783b1a7b67f0515ebc2d63fab10ce11a324d5843553a9e6a19022de91e4714754377abb12be7d2c101e35a1564f964fa0e23f51e18e48c",
        "url": "https://dbus.freedesktop.org/releases/dbus/dbus-1.16.6.tar.xz",
    },
    ("krb5", "krb5-1.22.3.tar.gz"): {
        "sha512": "0276d83dee90e76d50a506d22901e658212094c1191fc09b8510273b4bfc56195ab1dd1c80b5fd8288b4aa9323c62f0b60ab3f6227ea113b4712bc54cb144abb",
        "url": "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.3.tar.gz",
    },
    # The APKBUILD source= URL; distfiles v3.24 and edge lack 1.22.4 (aports
    # 3.24-stable main/krb5 1.22.4-r0).
    ("krb5", "krb5-1.22.4.tar.gz"): {
        "sha512": "969021454c4bf0c0498dfe39741df95162df00245bffb60e48686f3ff49df63456639071b61e87fa8880aff706d63f21826cd71e51070b885152e985afce00e5",
        "url": "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.4.tar.gz",
    },
    # The APKBUILD source= URL; distfiles v3.24 and edge lack 3.8.3
    # (aports 3.24-stable 45a0d26f security upgrade).
    ("libffi", "libffi-3.8.3.tar.gz"): {
        "sha512": "893b89cb647e2b7384fd75261513124b594637e7c9e228e9797cb9dda70f35516b8797e7240ab4d4c27c9dc64243b76bcf2287f34174572a8a9d738f1f4f0cc4",
        "url": "https://github.com/libffi/libffi/releases/download/v3.8.3/libffi-3.8.3.tar.gz",
    },
    ("libopenmpt", "libopenmpt-0.8.10+release.autotools.tar.gz"): {
        "sha512": "c6eba868e1f9b65a1c8a4829b461ffe8a1411527336de31131e1f2494f271d2f364ec6f884cbcd93bea7dedb85e18a601fb4537ebdee8f7a3c1eb6116ca7d592",
        "url": "https://lib.openmpt.org/files/libopenmpt/src/libopenmpt-0.8.10+release.autotools.tar.gz",
    },
    # The APKBUILD source= URL; distfiles v3.24 and edge carry only 2.6.0
    # and 2.6.1, not 2.6.2.
    ("libseccomp", "libseccomp-2.6.2.tar.gz"): {
        "sha512": "fffad60003ba2e098d0a3e7df6bf194eaf38fd597b0711c02c9c52e5263f680a1effbc34e11d9b200691b60784e911fc08c21f0b478f964cc185e8a1c86f9bd8",
        "url": "https://github.com/seccomp/libseccomp/releases/download/v2.6.2/libseccomp-2.6.2.tar.gz",
    },
    # The APKBUILD source= URL; no Alpine distfiles branch carries 3.5.10.
    ("openssl", "openssl-3.5.10.tar.gz"): {
        "sha512": "49493c3a39e46275140dba404d6f0130a5c9a55523284ac2982954fb4797eeb04ae5bccd01efc86f97444cff2416b3a1f684a664be8d7ca098455d9a741987dd",
        "url": "https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz",
    },
    # The APKBUILD source= URL; no Alpine distfiles branch carries 5.8.5.
    ("xz", "xz-5.8.5.tar.gz"): {
        "sha512": "7b1f6439cf69fac45cc5a70e038a6794eb0cbcbe00717e33da93ba20d01d01339d237dd3a8a6d683ffe111566a4d3d977ba2099ca4c76e7e861651b860252481",
        "url": "https://github.com/tukaani-project/xz/archive/refs/tags/v5.8.5/xz-5.8.5.tar.gz",
    },
}


class SourceFetchError(InputError):
    """Acquisition failed; retain every attempted route without a silent retry.

    ``download_url`` retries transport interruptions only (shared
    ``retry_transport`` policy) and records each one in its receipt, or on
    the raised error as ``transport_retries`` when they are exhausted. Route
    fallback and wrong bytes are unchanged: neither is ever retried.
    """

    def __init__(
        self,
        message: str,
        attempts: list[dict],
        *,
        origin: str | None = None,
        filename: str | None = None,
    ):
        # Name the failing source and every URL tried, with its status, in
        # the message itself: a build log shows only the traceback, not the
        # receipt. Every attempted URL is a public distfiles/upstream URL
        # built here, never a credential.
        if origin is not None:
            tried = "; ".join(
                f"{a.get('url')} (status {a.get('status')})" for a in attempts
            )
            message += f" (origin {origin}, source {filename}, tried {tried})"
        super().__init__(message)
        self.attempts = attempts


class HttpsOnlyRedirectHandler(HTTPRedirectHandler):
    """Follow a redirect only to another HTTPS URL, at most five hops.

    Cross-host HTTPS redirects are followed: GitHub release downloads (four
    current pins) redirect to a githubusercontent.com host, and every route's
    bytes are bound by the recipe SHA512 regardless of host. A plain-HTTP or
    other-scheme hop is refused before it is requested, and the redirect
    response is closed. The refusal is a URLError whose reason is a string,
    which ``is_transient_fetch_error`` treats as fatal, so it is never
    retried; it names the target without query, fragment or userinfo.
    """

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            if fp is not None:
                fp.close()
            raise URLError("refused non-HTTPS redirect to " + _redact_url(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# The receipt ships in the image. A redirect target can carry a signed token
# in its query (GitHub release assets do), and response headers can carry
# cookies or internal ids, so a recorded URL keeps scheme, host and path only,
# and recorded headers are this allowlist only.
RECORDED_HEADERS = frozenset({"content-length", "content-type", "etag", "last-modified"})


def _redact_url(url: str | None) -> str | None:
    if url is None:
        return None
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _recorded_headers(headers) -> dict:
    return {
        name: value
        for name, value in (headers or {}).items()
        if name.lower() in RECORDED_HEADERS
    }


# The upstream-fallback route follows a redirect only along these hops:
# from the key host to one of its listed hosts, and never onward. These are
# the hosts the hand-pinned routes were measured to redirect to on 2026-12-16
# (GitHub release assets and GitHub archive tarballs); every other pinned
# host serves directly. Trade-off: a project that moves its downloads behind
# a redirect to a new host needs this list (or a pin) updated.
UPSTREAM_FALLBACK_REDIRECTS = {
    "github.com": frozenset(
        {"release-assets.githubusercontent.com", "codeload.github.com"}
    ),
}


def _ascii_netloc(url: str) -> str | None:
    """Lower-cased netloc, or None when it is not pure ASCII (no casefold)."""
    netloc = urlsplit(url).netloc
    return netloc.lower() if netloc.isascii() else None


def _shown_host(url: str) -> str:
    """The host to name in an error: no userinfo, query or fragment."""
    return urlsplit(url).netloc.rpartition("@")[2] or "(none)"


class UpstreamFallbackRedirectHandler(HttpsOnlyRedirectHandler):
    """HttpsOnlyRedirectHandler plus the UPSTREAM_FALLBACK_REDIRECTS allowlist.

    The hop's source and target netlocs must match the allowlist exactly
    after ASCII lower-casing, so a port, userinfo, trailing dot, non-ASCII
    letter or look-alike suffix is refused. A refused redirect is closed and
    named by host only.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source, target = _ascii_netloc(req.full_url), _ascii_netloc(newurl)
        if newurl.startswith("https://") and target not in UPSTREAM_FALLBACK_REDIRECTS.get(
            source, ()
        ):
            if fp is not None:
                fp.close()
            raise URLError(
                "refused redirect from "
                + _shown_host(req.full_url)
                + " to "
                + _shown_host(newurl)
                + ": not on the upstream-fallback redirect allowlist"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = build_opener(HttpsOnlyRedirectHandler)
_FALLBACK_OPENER = build_opener(UpstreamFallbackRedirectHandler)


def urlopen(request: Request, *, timeout: float, allowlisted_redirects: bool = False):
    opener = _FALLBACK_OPENER if allowlisted_redirects else _OPENER
    return opener.open(request, timeout=timeout)


class RecipeSourceRefused(InputError):
    """The recipe's source= URL for a file cannot be resolved safely."""


def _refuse(condition: bool, message: str) -> None:
    if not condition:
        raise RecipeSourceRefused(message)


# Bounds on reading a recipe: no expanded value may exceed MAX_EXPANSION
# characters, and one recipe_source_url call may take at most
# RECIPE_BUDGET_SECONDS. Patterns are matched by a linear-time NFA
# (``_glob_ends``), never by backtracking. Exceeding a bound refuses.
MAX_EXPANSION = 4096
RECIPE_BUDGET_SECONDS = 2.0
_DEADLINE = [float("inf")]
_STAR, _ONE = 0, 1  # pattern tokens; every other token is a 1-character str


def _tick() -> None:
    _refuse(time.monotonic() < _DEADLINE[0], "recipe reading exceeded its time budget")


def _glob_ends(tokens: list, text: str) -> list[int]:
    """Return every k for which the glob ``tokens`` matches ``text[:k]``."""
    final = len(tokens)

    def closure(states):
        out, stack = set(), list(states)
        while stack:
            state = stack.pop()
            if state not in out:
                out.add(state)
                if state < final and tokens[state] == _STAR:
                    stack.append(state + 1)
        return out

    current, ends = closure({0}), []
    for k, char in enumerate(text):
        if final in current:
            ends.append(k)
        following = set()
        for state in current:
            if state < final:
                token = tokens[state]
                if token == _STAR:
                    following.add(state)
                elif token == _ONE or token == char:
                    following.add(state + 1)
        if not following:
            return ends
        current = closure(following)
        if k % 256 == 0:
            _tick()
    if final in current:
        ends.append(len(text))
    return ends


_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ASSIGNMENT = re.compile(r"(" + _NAME + r")=")
_PARAMETER = re.compile(r"(" + _NAME + r")(%%|%|##|#|//|/|:)?")


def _read_word(text: str, i: int) -> int:
    """Return the end of the shell word starting at ``i`` (quote-aware)."""
    while i < len(text) and text[i] not in " \t\n;":
        char = text[i]
        if char == "'":
            end = text.find("'", i + 1)
            _refuse(end >= 0, "unterminated single quote")
            i = end + 1
        elif char == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i = _skip_braces(text, i + 2) if text.startswith("${", i) else i + 1
            _refuse(i < len(text), "unterminated double quote")
            i += 1
        elif text.startswith("${", i):
            i = _skip_braces(text, i + 2)
        else:
            i += 1
    return i


def _skip_braces(text: str, i: int) -> int:
    """Return the index after the ``}`` closing a ``${`` that ends at ``i``."""
    depth, quote_char = 1, None
    while i < len(text):
        char = text[i]
        if quote_char:
            if char == quote_char:
                quote_char = None
        elif char in "'\"":
            quote_char = char
        elif text.startswith("${", i):
            depth += 1
            i += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise RecipeSourceRefused("unterminated ${ expansion")


def _expand(word: str, env: dict, *, pattern: bool = False):
    """Expand a recipe word from known variables only; never run shell.

    With ``pattern``, return a token list for ``_glob_ends`` in which only
    unquoted ``*`` and ``?`` are wildcards. Anything outside $name, ${name}
    and the ${name%...}, %%, #, ##, /, //, :offset[:length] forms is refused,
    as is a result longer than MAX_EXPANSION.
    """
    out, i, quoted = [], 0, False
    while i < len(word):
        _tick()
        _refuse(len(out) <= MAX_EXPANSION, "recipe word expands past the length cap")
        char = word[i]
        _refuse(char not in "\\`", "command substitution or escape in recipe word")
        if char == '"':
            quoted = not quoted
            i += 1
        elif char == "'" and not quoted:
            end = word.find("'", i + 1)
            _refuse(end > i, "unterminated single quote")
            out.extend(word[i + 1 : end])
            i = end + 1
        elif char == "$":
            _refuse(not word.startswith("$(", i), "command substitution in recipe word")
            if word.startswith("${", i):
                end = _skip_braces(word, i + 2)
                value = _parameter(word[i + 2 : end - 1], env)
                i = end
            else:
                match = re.match(_NAME, word[i + 1 :])
                _refuse(match is not None, "unsupported $ expansion in recipe word")
                value = _variable(match.group(), env)
                i += 1 + match.end()
            if pattern:
                _refuse(
                    quoted or not set(value) & set("*?["),
                    "glob characters in an unquoted pattern variable",
                )
            out.extend(value)
        else:
            if pattern and not quoted and char in "*?[":
                _refuse(char != "[", "bracket glob in recipe pattern")
                out.append(_STAR if char == "*" else _ONE)
            else:
                out.append(char)
            i += 1
    _refuse(not quoted, "unterminated double quote")
    _refuse(len(out) <= MAX_EXPANSION, "recipe word expands past the length cap")
    return out if pattern else "".join(out)


def _variable(name: str, env: dict) -> str:
    value = env.get(name)
    _refuse(value is not None, "recipe variable " + name + " is not resolvable")
    if isinstance(value, RecipeSourceRefused):
        raise RecipeSourceRefused("recipe variable " + name + ": " + str(value))
    return value


def _parameter(body: str, env: dict) -> str:
    match = _PARAMETER.match(body)
    _refuse(match is not None, "unsupported ${" + body + "} expansion")
    value = _variable(match.group(1), env)
    operator, rest = match.group(2), body[match.end() :]
    if operator is None:
        _refuse(rest == "", "unsupported ${" + body + "} expansion")
        return value
    if operator == ":":
        offsets = re.fullmatch(r"([0-9]+)(?::([0-9]+))?", rest)
        _refuse(offsets is not None, "unsupported ${" + body + "} expansion")
        start = int(offsets.group(1))
        length = offsets.group(2)
        return value[start:] if length is None else value[start : start + int(length)]
    if operator in {"/", "//"}:
        pieces = rest.split("/", 1)
        _refuse(
            len(pieces) == 2 and not set(pieces[0]) & set("*?[#%"),
            "unsupported ${" + body + "} substitution",
        )
        old, new = _expand(pieces[0], env), _expand(pieces[1], env)
        _refuse(old != "", "empty substitution pattern")
        count = value.count(old) if operator == "//" else min(1, value.count(old))
        _refuse(
            len(value) + count * (len(new) - len(old)) <= MAX_EXPANSION,
            "recipe substitution expands past the length cap",
        )
        return value.replace(old, new) if operator == "//" else value.replace(old, new, 1)
    tokens = _expand(rest, env, pattern=True)
    if operator in {"#", "##"}:
        ends = _glob_ends(tokens, value)
        return value[(min(ends) if operator == "#" else max(ends)) :] if ends else value
    ends = _glob_ends(tokens[::-1], value[::-1])  # suffix lengths
    return value[: len(value) - (min(ends) if operator == "%" else max(ends))] if ends else value


def _assignment(text: str, i: int):
    """Parse ``NAME=WORD`` at ``i``; return (name, word, end) or None."""
    match = _ASSIGNMENT.match(text, i)
    if match is None:
        return None
    end = _read_word(text, match.end())
    return match.group(1), text[match.end() : end], end


def _rest_of_line(text: str, i: int, *, allow: str = "") -> int | None:
    """Return the next line start if only blanks/comment/``allow`` follow."""
    match = re.compile(r"[ \t]*" + allow + r"[ \t]*(?:#[^\n]*)?(?:\n|$)").match(text, i)
    return match.end() if match else None


def _case_block(text: str, i: int, env: dict, opaque: set):
    """Evaluate ``case WORD in`` arms of the form ``PAT|PAT) NAME=WORD ;;``.

    Return (end, consumed): ``consumed`` is False when the block holds
    anything else, so its lines are treated as opaque by the caller.
    """
    end = re.compile(r"(?m)^esac[ \t]*(?:#[^\n]*)?(?:\n|$)").search(text, i)
    if end is None:
        return None
    header = re.compile(r"case[ \t]+(\S+)[ \t]+in[ \t]*\n").match(text, i)
    if header is None:
        return end.end(), False
    try:
        subject = _expand(header.group(1), env)
    except RecipeSourceRefused:
        return end.end(), False
    arms = []
    for line in text[header.end() : end.start()].splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        arm = re.fullmatch(r"[ \t]*\(?([^)]*)\)[ \t]*(.*)", line)
        if arm is None:
            return end.end(), False
        body, action = arm.group(2), None
        if body.strip() != ";;":
            parsed = _assignment(body, 0)
            if parsed is None or _rest_of_line(body, parsed[2], allow=";;") is None:
                return end.end(), False
            action = parsed[:2]
        arms.append((arm.group(1).split("|"), action))
    for patterns, action in arms:
        try:
            matched = any(
                len(subject) in _glob_ends(_expand(p.strip(), env, pattern=True), subject)
                for p in patterns
            )
        except RecipeSourceRefused:
            return end.end(), False
        if matched:
            if action is not None and action[0] not in opaque:
                env[action[0]] = _safe_expand(action[1], env)
            break
    return end.end(), True


_OPENERS = frozenset({"if", "for", "while", "until", "case", "select", "{"})
_CLOSERS = frozenset({"fi", "done", "esac", "}"})
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)(" + r"[A-Za-z0-9_.-]+" + r")\2")


def _opaque_statement_end(text: str, i: int) -> int:
    """Return the end of the unevaluated statement that starts at ``i``.

    The statement runs to the first unquoted newline at which every quote,
    ``$(``/``${``/backtick, line continuation, here-document, compound
    keyword block (if/for/while/until/case/select/{ to fi/done/esac/}) and,
    outside a case block, parenthesis has closed. Over-reading is safe: it
    only makes more names opaque, or leaves no top-level source=.
    """
    stack: list[str] = []
    parens = 0
    heredocs: list[tuple[bool, str]] = []
    token: list[str] = []

    def finish_token():
        word = "".join(token)
        token.clear()
        if word in _OPENERS:
            stack.append(word)
        elif word in _CLOSERS and stack:
            stack.pop()

    while i < len(text):
        _tick()
        char = text[i]
        if char == "\\":
            i += 2  # escaped character, including a line continuation
            continue
        if char == "'":
            end = text.find("'", i + 1)
            i = len(text) if end < 0 else end + 1
            token.append("'")
            continue
        if char == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] == "\\":
                    i += 2
                elif text.startswith("${", i):
                    i = _skip_braces(text, i + 2)
                else:
                    i += 1
            i += 1
            token.append('"')
            continue
        if char == "`":
            end = text.find("`", i + 1)
            i = len(text) if end < 0 else end + 1
            continue
        if text.startswith("${", i):
            i = _skip_braces(text, i + 2)
            token.append("$")
            continue
        if text.startswith("$(", i):
            depth, i = 1, i + 2
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            continue
        if char == "#" and not token:
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        heredoc = _HEREDOC.match(text, i) if text.startswith("<<", i) else None
        if heredoc is not None and not text.startswith("<<<", i):
            heredocs.append((heredoc.group(1) == "-", heredoc.group(3)))
            i = heredoc.end()
            continue
        if char in "()" and not (stack and stack[-1] == "case"):
            parens += 1 if char == "(" else -1
        if char in " \t\n;&|<>()":
            finish_token()
        else:
            token.append(char)
        i += 1
        if char == "\n":
            for strip_tabs, delimiter in heredocs:
                while i < len(text):
                    line_end = text.find("\n", i)
                    line_end = len(text) if line_end < 0 else line_end + 1
                    line = text[i:line_end].rstrip("\n")
                    i = line_end
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
            heredocs.clear()
            if not stack and parens <= 0:
                return i
    return len(text)


def _safe_expand(word: str, env: dict):
    try:
        return _expand(word, env)
    except RecipeSourceRefused as refused:
        return refused


def recipe_source_url(recipe: str, filename: str, *, origin: str, version: str) -> str:
    """Return the signed recipe's own source= URL for ``filename``.

    A deliberately small reader for APKBUILD text, which is shell: it never
    executes it. Top-level statements before ``source=`` are walked in order.
    ``NAME=WORD`` assignments and ``case $VAR in PAT) NAME=WORD ;; esac``
    blocks are evaluated; every other statement is opaque. An opaque
    statement runs to the end of its whole block (if/for/while/until/case/
    select/{ }/( ), here-document, continuation or multi-line quote), and each
    name it mentions outside full-line comments becomes unresolvable for good
    (so an assignment inside ``if ... fi`` or ``[ ... ] && _b=0$_b`` refuses
    that name, and an ``eval`` or ``.`` refuses the whole recipe). Every
    expanded value is capped at MAX_EXPANSION characters, patterns match in
    linear time, and the call is bounded by RECIPE_BUDGET_SECONDS. ``pkgname``
    must be the signed origin and ``pkgver`` the signed index version. Exactly
    one source= assignment is allowed. The matching entry is ``filename::URL``
    (split at the first ``::``, as abuild does) or a URL whose last path
    segment is ``filename``; it must be a plain https URL without credentials
    or a port whose host is a plain DNS name (ASCII, at least one dot, a
    top-level label starting with a letter, no IP literal, no punycode, not
    localhost), and every source entry must resolve so no unresolved entry
    could also name ``filename``. Anything else raises RecipeSourceRefused,
    and no request is made.
    """
    _DEADLINE[0] = time.monotonic() + RECIPE_BUDGET_SECONDS
    try:
        return _recipe_source_url(recipe, filename, origin=origin, version=version)
    finally:
        _DEADLINE[0] = float("inf")


# A plain DNS name: ASCII letters, digits and hyphens, at least one dot, and a
# top-level label that starts with a letter, so no IPv4 form (dotted, decimal,
# octal or hex) passes; no brackets, so no IPv6 literal passes.
_DNS_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_DNS_NAME = re.compile(
    "(?:" + _DNS_LABEL + r"\.)+(?!-)[a-z][a-z0-9-]{0,62}(?<!-)"
)


def _plain_dns_host(netloc: str) -> bool:
    host = netloc.lower()
    return (
        netloc.isascii()
        and _DNS_NAME.fullmatch(host) is not None
        and not any(label.startswith("xn--") for label in host.split("."))
        and host != "localhost"
        and not host.endswith(".localhost")
    )


def _recipe_source_url(recipe: str, filename: str, *, origin: str, version: str) -> str:
    _refuse(
        len(re.findall(r"(?m)^[^#\n]*(?<![A-Za-z0-9_$])source\+?=", recipe)) == 1,
        "recipe must assign source= exactly once",
    )
    env: dict = {}
    opaque: set = set()  # names an unevaluated statement mentions: sticky
    i = 0
    source_word = None
    while i < len(recipe):
        _tick()
        blank = _rest_of_line(recipe, i)
        if blank is not None and blank > i:
            i = blank
            continue
        parsed = _assignment(recipe, i)
        if parsed is not None:
            name, word, end = parsed
            line_end = _rest_of_line(recipe, end)
            if line_end is not None:
                if name == "source":
                    source_word = word
                    break
                if name not in opaque:
                    env[name] = _safe_expand(word, env)
                i = line_end
                continue
        if recipe.startswith("case", i):
            block = _case_block(recipe, i, env, opaque)
            if block is not None and block[1]:
                i = block[0]
                continue
        line_end = _opaque_statement_end(recipe, i)
        line = recipe[i:line_end]
        _refuse(
            re.search(r"(?m)(?:^|[;&|(]|\bthen|\bdo|\belse)\s*(?:eval|\.|source)\s", line)
            is None
            and re.search(r"(?<![A-Za-z0-9_$])eval(?![A-Za-z0-9_])", line) is None,
            "recipe runs eval or sources a file before source=",
        )
        # Full-line comments never run, so their words stay resolvable.
        code = re.sub(r"(?m)^[ \t]*#[^\n]*", "", line)
        for word in re.findall(_NAME, code):
            opaque.add(word)
            env[word] = RecipeSourceRefused("assigned or used by an unevaluated statement")
        i = line_end
    _refuse(source_word is not None, "no top-level source= assignment")
    _refuse(env.get("pkgname") == origin, "recipe pkgname is not the signed origin")
    signed = re.sub(r"-r[0-9]+$", "", version)
    _refuse(env.get("pkgver") == signed, "recipe pkgver is not the signed version " + signed)
    raw = source_word[1:-1] if source_word[:1] == source_word[-1:] == '"' else source_word
    _refuse('"' not in raw and "'" not in raw, "nested quotes in source=")
    url = None
    for entry in raw.split():
        expanded = _expand(entry, env)
        _refuse(
            not re.search(r"\s", expanded),
            "a recipe variable adds whitespace to source entry " + entry,
        )
        _refuse(
            "[" not in expanded and "]" not in expanded,
            "upstream source host is not a plain DNS name (bracketed literal) in "
            + entry,
        )
        # abuild's own split: the name is before the first "::" (${f%%::*}),
        # the URL after it (${f#*::}).
        name, separator, link = expanded.partition("::")
        if not separator:
            name, link = expanded.rsplit("/", 1)[-1], expanded
        if name != filename:
            continue
        _refuse(url is None, "more than one source= entry names " + filename)
        url = link
    _refuse(url is not None, "no source= entry names " + filename)
    _refuse("://" in url, "source= entry for " + filename + " is not a plain URL")
    parts = urlsplit(url)
    _refuse(parts.scheme == "https", "upstream source must be https: " + url)
    _refuse(
        parts.username is None and parts.password is None,
        "upstream source URL carries credentials",
    )
    _refuse(parts.port is None, "upstream source URL names a port")
    _refuse(
        bool(parts.hostname) and not parts.fragment and not re.search(r"\s", url),
        "upstream source URL is not a plain https URL",
    )
    _refuse(
        _plain_dns_host(parts.netloc),
        "upstream source host is not a plain DNS name: " + parts.netloc,
    )
    return url


def validate_destinations(output: Path, work: Path, receipt: Path) -> None:
    for path in [output, work, receipt]:
        require(
            not path.exists() and not path.is_symlink(),
            "fresh source output/work/receipt required",
        )
    a, b, c = output.resolve(), work.resolve(), receipt.resolve()
    require(
        not a.is_relative_to(b) and not b.is_relative_to(a),
        "source output/work must be disjoint",
    )
    require(
        not c.is_relative_to(a) and not c.is_relative_to(b),
        "source receipt must be outside output/work",
    )


def download_url(url: str, path: Path, *, allowlisted_redirects: bool = False) -> dict:
    require(
        url.startswith("https://") and not path.exists() and not path.is_symlink(),
        "HTTPS and fresh download destination required",
    )
    retries = []

    def download(_attempt: int) -> dict:
        request = Request(
            url, headers={"User-Agent": "ECM-exact-Alpine-source-builder/1.0"}
        )
        with urlopen(
            request, timeout=120, allowlisted_redirects=allowlisted_redirects
        ) as response:
            require(
                response.status == 200 and response.url.startswith("https://"),
                "successful HTTPS source response required",
            )
            size = 0
            with path.open("xb") as target:
                while data := response.read(1024 * 1024):
                    size += len(data)
                    require(size <= 512 * 1024**2, "oversized source/APK download")
                    target.write(data)
            return {
                "url": _redact_url(url),
                "final_url": _redact_url(response.url),
                "status": response.status,
                "headers": _recorded_headers(response.headers),
                "size": size,
                "sha256": sha256(path),
            }

    def discard_partial(attempt: int, error: BaseException) -> None:
        # Transport retries are recorded in the receipt, never silent, and
        # restart from an empty file. A final failure keeps its partial file.
        retries.append({"attempt": attempt, "error": str(error)})
        path.unlink(missing_ok=True)

    try:
        record = retry_transport(download, label=url, on_retry=discard_partial)
    except Exception as exc:
        # Carry the history onto the failure too, so an exhausted run is not
        # reported as a single failed attempt.
        exc.transport_retries = retries
        raise
    return {**record, "transport_retries": retries}


def _failed_attempt(url: str, error: BaseException, **fields) -> dict:
    return {
        "url": _redact_url(url),
        **fields,
        "error": str(error),
        "transport_retries": getattr(error, "transport_retries", []),
    }


def fetch_source(
    origin: str,
    filename: str,
    expected: str,
    target: Path,
    *,
    recipe: str | None = None,
    version: str | None = None,
) -> dict:
    """Fetch one APKBUILD source; ``expected`` is its signed-recipe SHA512.

    Routes, recorded per attempt and on the result as ``route``:
    ``primary`` (distfiles/v3.24); after a primary 404 only, ``pinned`` (an
    UPSTREAM_ROUTES entry whose sha512 is ``expected``) or else
    ``edge-fallback`` (distfiles/edge, same filename); after an edge 404
    only, ``upstream-fallback``: the URL that ``recipe`` (the signed APKBUILD
    text, at signed package ``version``) names for ``filename``, resolved
    only then. A failed pin is final. Every route must yield bytes whose
    SHA512 is ``expected``; wrong bytes are never retried or rerouted.
    """
    attempts = []
    name = quote(filename, safe="")
    route, url = "primary", DISTFILES + name
    try:
        attempts.append({**download_url(url, target), "route": route})
    except HTTPError as exc:
        attempts.append(
            _failed_attempt(
                url,
                exc,
                route=route,
                status=exc.code,
                headers=_recorded_headers(exc.headers),
            )
        )
        if exc.code != FALLBACK_STATUS:
            raise SourceFetchError(
                "source retrieval failed; no alternate route on HTTP status "
                + str(exc.code),
                attempts,
                origin=origin,
                filename=filename,
            ) from exc
        pinned = UPSTREAM_ROUTES.get((origin, filename))
        if pinned is not None and pinned["sha512"] == expected:
            route, url = "pinned", pinned["url"]
        else:
            route, url = "edge-fallback", EDGE_DISTFILES + name
        try:
            attempts.append({**download_url(url, target), "route": route})
        except (HTTPError, URLError, OSError) as failed:
            attempts.append(
                _failed_attempt(
                    url, failed, route=route, status=getattr(failed, "code", None)
                )
            )
            if route != "edge-fallback" or getattr(failed, "code", None) != FALLBACK_STATUS:
                raise SourceFetchError(
                    route + " source retrieval failed after primary 404",
                    attempts,
                    origin=origin,
                    filename=filename,
                ) from failed
            try:
                _refuse(recipe is not None and version is not None, "no signed recipe")
                url = recipe_source_url(
                    recipe, filename, origin=origin, version=version
                )
            except RecipeSourceRefused as refused:
                raise SourceFetchError(
                    "edge-fallback source retrieval failed after primary 404;"
                    " upstream-fallback refused: " + str(refused),
                    attempts,
                    origin=origin,
                    filename=filename,
                ) from failed
            route = "upstream-fallback"
            try:
                attempts.append(
                    {
                        **download_url(url, target, allowlisted_redirects=True),
                        "route": route,
                    }
                )
            except (HTTPError, URLError, OSError) as upstream:
                attempts.append(
                    _failed_attempt(
                        url,
                        upstream,
                        route=route,
                        status=getattr(upstream, "code", None),
                    )
                )
                raise SourceFetchError(
                    route + " source retrieval failed after primary and edge 404",
                    attempts,
                    origin=origin,
                    filename=filename,
                ) from upstream
    except (URLError, OSError) as exc:
        attempts.append(_failed_attempt(url, exc, route=route))
        raise SourceFetchError(
            "source retrieval failed; no alternate on transport/authentication error",
            attempts,
            origin=origin,
            filename=filename,
        ) from exc
    with target.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha512").hexdigest()
    if actual != expected:
        raise SourceFetchError(
            route
            + " source SHA512 mismatch against the APKBUILD sha512sums row;"
            " no alternate on wrong bytes",
            attempts,
            origin=origin,
            filename=filename,
        )
    return {
        "filename": filename,
        "route": route,
        "sha512": actual,
        "sha256": sha256(target),
        "attempts": attempts,
    }


def select_packages(
    plan: dict, indexes: dict[str, list[dict]]
) -> dict[str, tuple[str, dict]]:
    pending = {p["name"] for p in plan["unresolved_packages"]}
    require(pending <= OWNED_PENDING, "unknown unresolved runtime source subject")
    virtual = {p["name"] for p in plan["virtual_packages"]}
    result = {}
    for package in plan["packages"]:
        if package["name"] in pending | virtual:
            continue
        fields = package["fields"]
        matches = [
            (repo, row)
            for repo, rows in indexes.items()
            for row in rows
            if all(
                row.get(k) == fields.get(k)
                for k in ["C", "P", "V", "A", "o", "c", "L", "S", "I", "T", "U"]
            )
        ]
        require(
            len(matches) == 1,
            "exact unique signed-index runtime package subject required: "
            + package["name"],
        )
        result[package["name"]] = matches[0]
    require(bool(result), "nonempty exact external runtime package selection required")
    return result


def copy_record(source: Path, output: Path, name: str) -> dict:
    require(
        source.is_file() and not source.is_symlink(),
        "regular exact source input required",
    )
    target = output / name
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256(source)
    if target.exists():
        require(
            target.is_file() and not target.is_symlink() and sha256(target) == digest,
            "conflicting duplicate source delivery path",
        )
    else:
        shutil.copyfile(source, target)
        target.chmod(0o644)
    require(sha256(target) == digest, "copied source input bytes differ")
    return {"path": name, "sha256": digest}


def git_command(repo: Path, args: list[str], env: dict[str, str], log: Path) -> bytes:
    command = ["git", "-C", str(repo), *args]
    result = subprocess.run(
        command, check=False, capture_output=True, env=env, timeout=900
    )
    with log.open("ab") as output:
        output.write((json.dumps(command) + "\n").encode())
        output.write(result.stderr)
        output.write(("exit=" + str(result.returncode) + "\n").encode())
    require(
        result.returncode == 0,
        "exact original Git object retrieval failed; see " + str(log),
    )
    return result.stdout


def prepare(
    capture_path: Path, machine: str, output: Path, work: Path, receipt_path: Path
) -> dict:
    validate_destinations(output, work, receipt_path)
    require(machine in KEYS, "unsupported source architecture")
    validate_repositories(
        Path("/etc/alpine-release").read_text(),
        Path("/etc/apk/repositories").read_text(),
    )
    capture = read_json(capture_path)
    plan = source_plan(capture, machine)
    output.mkdir(parents=True)
    work.mkdir(parents=True)
    fetched = []
    groups = []
    try:
        key_root = Path("/usr/share/apk/keys").resolve()
        for name, digest in KEYS[machine].items():
            source = key_root / machine / name
            resolved = source.resolve()
            require(
                resolved.is_relative_to(key_root) and sha256(resolved) == digest,
                "official source verification key differs from approved bytes",
            )
            copy_record(resolved, output, "keys/" + name)
        inventory = copy_record(capture_path, output, "inventory.json")
        indexes = {}
        index_files = []
        for repository in REPOSITORIES:
            name = repository.rsplit("/", 1)[-1]
            path = work / (name + "-APKINDEX.tar.gz")
            fetched.append(
                download_url(repository + "/" + machine + "/APKINDEX.tar.gz", path)
            )
            verify_signature(path, output / "keys")
            indexes[name] = index_rows(path, machine)
            index_files.append(
                {
                    "repository": name,
                    **copy_record(path, output, "indexes/" + name + "-APKINDEX.tar.gz"),
                }
            )
        selected = select_packages(plan, indexes)
        packages = []
        for number, (name, (repo, metadata)) in enumerate(selected.items(), 1):
            filename = metadata["P"] + "-" + metadata["V"] + ".apk"
            path = work / filename
            url = (
                next(r for r in REPOSITORIES if r.endswith("/" + repo))
                + "/"
                + machine
                + "/"
                + filename
            )
            fetched.append(download_url(url, path))
            require(
                path.stat().st_size == int(metadata["S"]),
                "downloaded APK differs from exact signed-index size",
            )
            verify_signature(path, output / "keys")
            bind_apk_control(path, metadata, machine)
            packages.append(
                {
                    "repository": repo,
                    **copy_record(path, output, "packages/" + filename),
                    "index_record": metadata,
                }
            )
            print(
                f"Authenticated external APK {number}/{len(selected)}: {name}",
                flush=True,
            )
        git_home = work / "git-home"
        git_home.mkdir()
        repo = work / "aports.git"
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(git_home),
            "LC_ALL": "C",
            "TZ": "UTC",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        log = work / "git-fetch.log"
        result = subprocess.run(
            ["git", "init", "--bare", str(repo)],
            check=False,
            capture_output=True,
            env=env,
            timeout=30,
        )
        require(
            result.returncode == 0, "cannot create isolated source Git object store"
        )
        for args in [
            ["remote", "add", "origin", GIT_ORIGIN],
            ["config", "remote.origin.promisor", "true"],
            ["config", "remote.origin.partialclonefilter", "blob:none"],
        ]:
            git_command(repo, args, env, log)
        commits = sorted({r["commit"] for r in plan["source_groups"]})
        require(0 < len(commits) <= 4096, "bounded complete source commit set required")
        git_command(
            repo,
            [
                "fetch",
                "--no-tags",
                "--depth=1",
                "--filter=blob:none",
                "origin",
                *commits,
            ],
            env,
            log,
        )
        for number, group in enumerate(plan["source_groups"], 1):
            origin = group["origin"]
            commit_id = group["commit"]
            matches = []
            for prefix in ["main", "community"]:
                path = prefix + "/" + origin
                entry = (
                    git_command(repo, ["ls-tree", commit_id, "--", path], env, log)
                    .decode()
                    .strip()
                )
                if entry:
                    matches.append((path, entry))
            require(
                len(matches) == 1,
                "exact unique main/community source recipe path required",
            )
            git_path, entry = matches[0]
            expected_tree = entry.split()[2]
            commit = git_command(repo, ["cat-file", "commit", commit_id], env, log)
            root_id = commit.split(b"\n", 1)[0][5:].decode()
            parent_id = (
                git_command(
                    repo,
                    ["rev-parse", commit_id + ":" + git_path.split("/")[0]],
                    env,
                    log,
                )
                .decode()
                .strip()
            )
            trees = {
                oid: git_command(repo, ["cat-file", "tree", oid], env, log)
                for oid in [root_id, parent_id]
            }
            require(
                bind_git_recipe(commit_id, commit, trees, git_path, origin=origin)
                == expected_tree,
                "original recipe Git path binding mismatch",
            )
            objects = []
            for kind, oid, data in [
                ("commit", commit_id, commit),
                *[("tree", oid, data) for oid, data in trees.items()],
            ]:
                source = work / (kind + "-" + oid)
                if source.exists():
                    require(
                        source.read_bytes() == data,
                        "conflicting original Git object bytes",
                    )
                else:
                    source.write_bytes(data)
                objects.append(
                    {
                        **copy_record(source, output, "objects/" + kind + "-" + oid),
                        "kind": kind,
                        "git_id": oid,
                    }
                )
            body = git_command(
                repo, ["show", commit_id + ":" + git_path + "/APKBUILD"], env, log
            )
            archive = work / (origin + "-" + commit_id + ".tar")
            archive.write_bytes(
                git_command(
                    repo,
                    ["archive", "--format=tar", commit_id + ":" + git_path],
                    env,
                    log,
                )
            )
            recipe_sha = hashlib.sha256(body).hexdigest()
            tree = recipe_tree(archive, expected_tree, recipe_sha)
            recipe = {
                **copy_record(archive, output, "recipes/" + archive.name),
                "apkbuild_sha256": recipe_sha,
            }
            sources = {}
            for filename, expected in tree["checksums"].items():
                if filename in tree["entries"]:
                    continue
                source = work / (origin + "-" + commit_id + "-" + filename)
                fetched.append(
                    fetch_source(
                        origin,
                        filename,
                        expected,
                        source,
                        recipe=tree["entries"]["APKBUILD"]["bytes"].decode(),
                        version=group["package_version"],
                    )
                )
                sources[filename] = copy_record(
                    source,
                    output,
                    "sources/" + origin + "/" + commit_id + "/" + filename,
                )
            groups.append(
                {
                    **group,
                    "git_path": git_path,
                    "git_objects": objects,
                    "recipe": recipe,
                    "sources": sources,
                }
            )
            print(
                f"Prepared exact original source group {number}/{len(plan['source_groups'])}: {origin}",
                flush=True,
            )
        manifest = {
            "schema_version": 1,
            "architecture": machine,
            "inventory": inventory,
            "indexes": index_files,
            "packages": packages,
            "source_groups": groups,
        }
        (output / "index.json").write_text(
            json.dumps(manifest, sort_keys=True, indent=2) + "\n"
        )
        result = verify(output, capture)
        receipt = {
            "status": "PREPARED_AND_VERIFIED_EXTERNAL_SOURCE_LAYER_ONLY",
            "full_runtime_source_acceptance": False,
            "result": result,
            "index_sha256": sha256(output / "index.json"),
            "acquisition": fetched,
            "scope": "Exact original external APK/source evidence only. Builder-only packages are excluded by the prior runtime capture. No package/recipe/target execution, runtime trust change or aggregate source/advisory acceptance.",
        }
    except Exception as exc:
        receipt = {
            "status": "EXTERNAL_SOURCE_PREPARATION_FAILED",
            "full_runtime_source_acceptance": False,
            "error": str(exc),
            "error_type": type(exc).__name__,
            "acquisition": fetched,
            "source_attempts": getattr(exc, "attempts", []),
            # Set when a direct APKINDEX/APK download exhausted its retries.
            "transport_retries": getattr(exc, "transport_retries", []),
            "scope": "Failed preparation supplies no source acceptance. Partial files and failed attempts are retained.",
        }
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        raise
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-inventory", type=Path, required=True)
    parser.add_argument("--architecture", choices=sorted(KEYS), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--receipt-file", type=Path, required=True)
    args = parser.parse_args()
    record = prepare(
        args.runtime_inventory.absolute(),
        args.architecture,
        args.output_dir.absolute(),
        args.work_dir.absolute(),
        args.receipt_file.absolute(),
    )
    print(
        json.dumps(
            {"status": record["status"], "result": record["result"]}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()
