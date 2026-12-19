"""Build-only acquisition of exact stable-Alpine external APK/source evidence.

No package installation, recipe execution or target execution. The original
runtime capture must precede builder-only package additions. The delivered graph
is reauthenticated offline by verify_alpine_external_sources before success, but
neither tool grants aggregate runtime source, license or advisory clearance.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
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
from build_native_runtime import is_transient_fetch_error, retry_transport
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
# tarball reaches distfiles/v3.24. When that primary URL is unavailable (see
# ``mirror_unavailable``) and no checksum-matching pin exists, the SAME
# filename is fetched from Alpine's edge distfiles directory. It is accepted
# only if its SHA512 equals the APKBUILD sha512sums row, the same check every
# route passes. Never another version or filename.
EDGE_DISTFILES = "https://distfiles.alpinelinux.org/distfiles/edge/"
# enhancedchannelmanager-zazmk.9 (orchestrator decision 2026-12-17): a mirror
# that is down is treated like a mirror that lacks the file. HTTP 404, any
# 5xx, and a connection or timeout error (``is_transient_fetch_error`` after
# ``download_url``'s bounded retries, FETCH_ATTEMPTS per route) move a
# distfiles route on to the next route. Every other 4xx (401, 403, 410, 418,
# 429 included) and every non-transient transport failure (a TLS certificate
# failure, a refused redirect) stays fatal with no alternate: those may be a
# block, an authentication change or a policy refusal, not a missing file.
# Integrity does not depend on this choice: every route's bytes must match
# the recipe's sha512sums row.
FALLBACK_STATUS = 404
# enhancedchannelmanager-zazmk.8 (Policy: reverses the "no general fallback
# to APKBUILD source URLs" choice recorded with the dbus pin, d9c6eb83c): when
# distfiles/v3.24 AND distfiles/edge are both unavailable and no
# checksum-matching pin exists, the URL that the signed recipe's own source=
# names for that exact filename is fetched (``recipe_source_url``). The host
# is therefore the one Alpine's recipe names, read from the APKBUILD bytes
# bound to the signed-index commit; HTTPS only, no credentials, default port.
# Accepted only if its SHA512 equals the same recipe's sha512sums row.
#
# Hand-pinned upstream-project routes, keyed (origin, filename) with the
# recipe's "sha512" and the "url" to fetch, for a source no Alpine distfiles
# branch carries AND whose recipe the reader refuses. A pin whose sha512
# matches the recipe row takes precedence over both fallbacks. Empty since
# enhancedchannelmanager-zazmk.9: the eight former pins (dbus, krb5 x2, libffi,
# libopenmpt, libseccomp, openssl, xz) each resolved through the recipe
# fallback to the identical URL and sha512. Kept, with its route and tests, for
# a future source the recipe reader refuses. Never add a pin the fallback
# already resolves, and never one for distfiles/edge.
UPSTREAM_ROUTES: dict[tuple[str, str], dict[str, str]] = {}


def mirror_unavailable(error: BaseException) -> bool:
    """True when a distfiles route may fall through to the next route."""
    if isinstance(error, HTTPError):
        return error.code == FALLBACK_STATUS or 500 <= error.code <= 599
    return is_transient_fetch_error(error)


# enhancedchannelmanager-ljqo4: bounded retries for every source route.
# GitLab's anti-bot proxy (go-away, per the response's Via header) answered a
# GitHub runner's upstream-fallback request with HTTP 418 twice on
# 2026-12-18, while the same URL served 200 to every request shape tried from
# a workstation and to the rerun. Each source route (primary, pinned,
# edge-fallback, upstream-fallback) therefore retries these statuses, every
# 5xx and every transport interruption (``is_transient_fetch_error``):
# exponential backoff from SOURCE_BACKOFF_SECONDS, capped, plus jitter; a
# Retry-After header lengthens a wait up to RETRY_AFTER_CAP_SECONDS. One
# source gets SOURCE_FETCH_BUDGET_SECONDS across all of its routes: no wait
# that would cross it is started and every request's timeout is cut to what
# is left, so a real outage still fails within a few minutes. HTTP 404 is
# never retried; it moves to the next route as before. Retrying changes no
# verdict: each attempt starts from an empty file, and the bytes that
# finally arrive must still match the signed recipe's sha512sums row.
SOURCE_RETRY_STATUSES = frozenset({408, 418, 425, 429})
SOURCE_FETCH_ATTEMPTS = 5
SOURCE_BACKOFF_SECONDS = 2.0
SOURCE_BACKOFF_CAP_SECONDS = 30.0
SOURCE_JITTER_SECONDS = 1.0
RETRY_AFTER_CAP_SECONDS = 60.0
SOURCE_FETCH_BUDGET_SECONDS = 240.0
SOURCE_REQUEST_TIMEOUT_SECONDS = 120.0
# The most bytes one source, APK or rebuilt archive may be.
MAX_SOURCE_BYTES = 512 * 1024**2
# Below this much remaining budget no further request is started.
SOURCE_MIN_REQUEST_SECONDS = 5.0


def _now() -> float:
    return time.monotonic()


def source_failure_is_transient(error: BaseException) -> bool:
    """True when a source-route attempt is worth another bounded try."""
    if isinstance(error, HTTPError):
        return error.code in SOURCE_RETRY_STATUSES or 500 <= error.code <= 599
    return is_transient_fetch_error(error)


def retry_after_seconds(error: BaseException) -> float | None:
    """Seconds a Retry-After header asks for, or None when absent/unusable."""
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return None
    value = str(value).strip()
    # ASCII digits only, at most 10: str.isdigit() also accepts '²' or '٣'
    # (headers arrive latin-1 decoded), which float() refuses (review).
    if re.fullmatch(r"[0-9]{1,10}", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return None
    if when is None or when.tzinfo is None:
        return None
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def source_backoff(attempt: int, error: BaseException) -> float:
    """Wait before attempt ``attempt + 1``: backoff, jitter, Retry-After."""
    delay = min(
        SOURCE_BACKOFF_SECONDS * 2 ** (attempt - 1), SOURCE_BACKOFF_CAP_SECONDS
    ) + random.uniform(0, SOURCE_JITTER_SECONDS)
    asked = retry_after_seconds(error)
    if asked is not None:
        delay = max(delay, min(asked, RETRY_AFTER_CAP_SECONDS))
    return delay


class SourceBudgetSpent(InputError):
    """Less than SOURCE_MIN_REQUEST_SECONDS of a source's budget is left."""


def retry_source(operation, *, label: str, deadline: float, on_retry):
    """Run ``operation(attempt, timeout)`` under the source retry policy.

    ``on_retry(attempt, error, wait)`` runs before each retry and must
    discard partial output. A non-transient error, the last attempt's error,
    or the error after which the budget cannot cover another wait plus a
    minimal request, is re-raised unchanged. No request is started with
    less than SOURCE_MIN_REQUEST_SECONDS left (a route that begins after an
    earlier one spent the budget): that raises SourceBudgetSpent.
    """
    for attempt in range(1, SOURCE_FETCH_ATTEMPTS + 1):
        timeout = min(SOURCE_REQUEST_TIMEOUT_SECONDS, deadline - _now())
        if timeout < SOURCE_MIN_REQUEST_SECONDS:
            raise SourceBudgetSpent(
                f"{label}: not requested, the {SOURCE_FETCH_BUDGET_SECONDS:.0f}s"
                " per-source fetch budget is spent"
            )
        try:
            return operation(attempt, timeout)
        except Exception as exc:
            if not source_failure_is_transient(exc):
                raise
            if isinstance(exc, HTTPError):
                exc.close()
            wait = source_backoff(attempt, exc)
            if (
                attempt == SOURCE_FETCH_ATTEMPTS
                or _now() + wait + SOURCE_MIN_REQUEST_SECONDS > deadline
            ):
                exc.source_attempts = attempt
                raise
            on_retry(attempt, exc, wait)
            print(
                f"transient source fetch failure: {label} (attempt {attempt}/"
                f"{SOURCE_FETCH_ATTEMPTS}): {exc}; retry in {wait:.1f}s",
                flush=True,
            )
            time.sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def _one_line(text: str) -> str:
    """Collapse to one printable line (one searchable log line)."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


class SourceFetchError(InputError):
    """Acquisition failed; retain every attempted route and retry.

    Source routes retry under ``retry_source`` (ljqo4); APKINDEX/APK files
    keep the shared ``retry_transport`` policy. Every retry is recorded in
    the receipt, or on the raised error as ``transport_retries`` when they
    are exhausted. Wrong bytes are never retried or rerouted: ``integrity``
    is True only for that failure.
    """

    def __init__(
        self,
        message: str,
        attempts: list[dict],
        *,
        origin: str | None = None,
        filename: str | None = None,
        integrity: bool = False,
    ):
        # Name the failing source and every URL tried, with its status and
        # attempt count, in the message itself: a build log shows only the
        # traceback, not the receipt. Every attempted URL is a public
        # distfiles/upstream URL built here, never a credential.
        if origin is not None:
            tried = "; ".join(f"{a.get('url')} ({_tried(a)})" for a in attempts)
            message += f" (origin {origin}, source {filename}, tried {tried})"
        super().__init__(message)
        self.attempts = attempts
        self.integrity = integrity


def _tried(attempt: dict) -> str:
    if "git" in attempt:
        return "git " + attempt["git"]
    shown = f"status {attempt.get('status')}"
    count = len(attempt.get("transport_retries") or []) + 1
    if count > 1:
        shown += f", {count} attempts"
    return shown


class GitFetchError(InputError):
    """A git network operation still failed after its bounded retries."""


def failure_error_line(error: BaseException) -> str | None:
    """One ``::error::`` line for a fetch failure; None for anything else.

    It is printed inside ``docker build``, where BuildKit prefixes every
    line, so GitHub does not render it as an annotation: it is a searchable
    line in the build log.

    It says which kind of failure this is: an upstream that did not serve
    (retrying later or rerunning may pass) or bytes that failed
    verification (never retried, needs a person).
    """
    if isinstance(error, SourceFetchError) and error.integrity:
        kind = "integrity failure: fetched source bytes failed verification"
    elif isinstance(error, (SourceFetchError, GitFetchError)):
        kind = "upstream fetch failure, not an integrity failure"
    else:
        return None
    return "::error::" + _one_line(f"{kind}: {error}")


class HttpsOnlyRedirectHandler(HTTPRedirectHandler):
    """Follow a redirect only to another HTTPS URL, at most five hops.

    Cross-host HTTPS redirects are followed: GitHub release downloads
    redirect to a githubusercontent.com host, and every route's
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
# the hosts the former hand-pinned routes were measured to redirect to on
# 2026-12-16 and again on 2026-12-17 (GitHub release assets and GitHub archive
# tarballs); every other formerly pinned host serves directly. Trade-off: a
# project that moves its downloads behind a redirect to a new host needs this
# list (or a pin) updated.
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
    assignments = [
        recipe.count("\n", 0, match.start()) + 1
        for match in re.finditer(r"(?m)^[^#\n]*(?<![A-Za-z0-9_$])source\+?=", recipe)
    ]
    _refuse(
        len(assignments) == 1,
        "recipe must assign source= exactly once: it assigns source= "
        + str(len(assignments))
        + " times"
        + (" (lines " + ", ".join(map(str, assignments)) + ")" if assignments else "")
        + "; a loop, conditional or architecture-specific append is not evaluated",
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
        where = "assigned or used by an unevaluated statement at line " + str(
            recipe.count("\n", 0, i) + 1
        )
        for word in re.findall(_NAME, code):
            if word not in opaque:
                opaque.add(word)
                env[word] = RecipeSourceRefused(where)
        i = line_end
    _refuse(source_word is not None, "no top-level source= assignment")
    for name in ["pkgname", "pkgver"]:
        value = env.get(name)
        _refuse(
            not isinstance(value, RecipeSourceRefused),
            "recipe " + name + " is not resolvable: " + str(value),
        )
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


def download_url(
    url: str,
    path: Path,
    *,
    allowlisted_redirects: bool = False,
    deadline: float | None = None,
) -> dict:
    """Download ``url`` to a fresh ``path``.

    Without ``deadline`` (APKINDEX and APK files) the shared
    ``retry_transport`` policy applies. With it (every source route, ljqo4)
    ``retry_source`` applies, bounded by that monotonic deadline.
    """
    require(
        url.startswith("https://") and not path.exists() and not path.is_symlink(),
        "HTTPS and fresh download destination required",
    )
    retries = []

    def download(_attempt: int, timeout: float = 120) -> dict:
        request = Request(
            url, headers={"User-Agent": "ECM-exact-Alpine-source-builder/1.0"}
        )
        with urlopen(
            request, timeout=timeout, allowlisted_redirects=allowlisted_redirects
        ) as response:
            require(
                response.status == 200 and response.url.startswith("https://"),
                "successful HTTPS source response required",
            )
            size = 0
            with path.open("xb") as target:
                while data := response.read(1024 * 1024):
                    size += len(data)
                    require(size <= MAX_SOURCE_BYTES, "oversized source/APK download")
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

    def discard_source_partial(attempt: int, error: BaseException, wait: float) -> None:
        discard_partial(attempt, error)
        retries[-1]["status"] = getattr(error, "code", None)
        retries[-1]["wait_seconds"] = round(wait, 3)

    try:
        if deadline is None:
            record = retry_transport(download, label=url, on_retry=discard_partial)
        else:
            record = retry_source(
                download,
                label=_redact_url(url),
                deadline=deadline,
                on_retry=discard_source_partial,
            )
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


def _outcome(error: BaseException) -> str:
    """Name a failed attempt for the next route's error message."""
    code = getattr(error, "code", None)
    return "HTTP " + str(code) if code is not None else "a connection error"


def fetch_source(
    origin: str,
    filename: str,
    expected: str,
    target: Path,
    *,
    recipe: str | None = None,
    version: str | None = None,
    git: dict | None = None,
) -> dict:
    """Fetch one APKBUILD source; ``expected`` is its signed-recipe SHA512.

    Routes, recorded per attempt and on the result as ``route``:
    ``primary`` (distfiles/v3.24); when it is unavailable
    (``mirror_unavailable``: 404, any 5xx, or a connection/timeout error after
    bounded retries), ``pinned`` (an UPSTREAM_ROUTES entry whose sha512 is
    ``expected``) or else ``edge-fallback`` (distfiles/edge, same filename);
    when edge is unavailable too, ``upstream-fallback``: the URL that
    ``recipe`` (the signed APKBUILD text, at signed package ``version``) names
    for ``filename``, resolved only then. When that upstream fetch fails
    transiently on a gitlab.alpinelinux.org archive URL and ``git`` (the
    ``work``, ``env`` and ``log`` of the Git object store) is given,
    ``gitlab-git-archive``: the archive rebuilt from the exact Git objects
    (``reconstruct_gitlab_archive``). Any other failure on a distfiles
    route, a failed pin and a failed upstream fetch are final. Every route
    must yield bytes whose SHA512 is ``expected``; wrong bytes are never
    retried or rerouted.
    """
    attempts = []
    name = quote(filename, safe="")
    deadline = _now() + SOURCE_FETCH_BUDGET_SECONDS

    def set_aside_partial() -> None:
        # An earlier route's last attempt may have left a partial file at the
        # target (review finding 3). Keep it aside as evidence; it is never
        # read again, and only this route's complete bytes are SHA512-checked.
        if attempts and (target.exists() or target.is_symlink()):
            kept = target.with_name(target.name + ".partial-" + attempts[-1]["route"])
            require(
                not kept.exists() and not kept.is_symlink(),
                "partial source evidence path already exists",
            )
            target.rename(kept)
            attempts[-1]["partial_kept_as"] = kept.name

    def attempt(route: str, url: str, **options) -> BaseException | None:
        set_aside_partial()
        try:
            attempts.append(
                {
                    **download_url(url, target, deadline=deadline, **options),
                    "route": route,
                }
            )
        except SourceBudgetSpent as spent:
            attempts.append(_failed_attempt(url, spent, route=route, status=None))
            raise fail(
                route + " source retrieval not started: the "
                + f"{SOURCE_FETCH_BUDGET_SECONDS:.0f}s per-source fetch budget"
                " is spent",
                spent,
            )
        except (HTTPError, URLError, OSError) as failed:
            fields = {"route": route, "status": getattr(failed, "code", None)}
            if isinstance(failed, HTTPError):
                fields["headers"] = _recorded_headers(failed.headers)
            attempts.append(_failed_attempt(url, failed, **fields))
            return failed
        return None

    def fail(message: str, cause: BaseException | None) -> SourceFetchError:
        error = SourceFetchError(message, attempts, origin=origin, filename=filename)
        error.__cause__ = cause
        return error

    def final(route: str, failed: BaseException, after: str) -> SourceFetchError:
        if isinstance(failed, HTTPError):
            reason = "no alternate route on HTTP status " + str(failed.code)
        else:
            reason = "no alternate on transport/authentication error"
        prefix = (route + " " if route else "") + "source retrieval failed" + after
        return fail(prefix + "; " + reason, failed)

    route = "primary"
    primary = attempt(route, DISTFILES + name)
    if primary is not None:
        if not mirror_unavailable(primary):
            raise final("", primary, "")
        pinned = UPSTREAM_ROUTES.get((origin, filename))
        after = " after primary " + _outcome(primary)
        if pinned is not None and pinned["sha512"] == expected:
            route = "pinned"
            failed = attempt(route, pinned["url"])
            if failed is not None:
                raise fail(route + " source retrieval failed" + after, failed)
        else:
            route = "edge-fallback"
            edge = attempt(route, EDGE_DISTFILES + name)
            if edge is not None:
                if not mirror_unavailable(edge):
                    raise final(route, edge, after)
                after += " and edge " + _outcome(edge)
                try:
                    _refuse(recipe is not None and version is not None, "no signed recipe")
                    url = recipe_source_url(
                        recipe, filename, origin=origin, version=version
                    )
                except RecipeSourceRefused as refused:
                    raise fail(
                        "edge-fallback source retrieval failed" + after
                        + "; upstream-fallback refused: " + str(refused),
                        edge,
                    )
                route = "upstream-fallback"
                failed = attempt(route, url, allowlisted_redirects=True)
                if failed is not None:
                    rebuild = (
                        gitlab_archive_route(url, filename)
                        if git is not None and source_failure_is_transient(failed)
                        else None
                    )
                    if rebuild is None:
                        raise fail(route + " source retrieval failed" + after, failed)
                    upstream_failed = route + " source retrieval failed" + after
                    route = GITLAB_GIT_ROUTE
                    set_aside_partial()
                    try:
                        attempts.append(
                            {
                                **reconstruct_gitlab_archive(
                                    rebuild, target, deadline=deadline, **git
                                ),
                                "route": route,
                            }
                        )
                    except (InputError, OSError, subprocess.SubprocessError) as rebuilt:
                        attempts.append(
                            {
                                "url": rebuild["repository"],
                                "route": route,
                                "status": None,
                                "git": _rebuild_outcome(rebuilt),
                                "error": str(rebuilt),
                                "transport_retries": [],
                            }
                        )
                        raise fail(
                            upstream_failed + "; " + route + " rebuild failed", rebuilt
                        )
    with target.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha512").hexdigest()
    if actual != expected:
        # A rebuilt archive can also differ because the rebuild no longer
        # reproduces GitLab's bytes (another compressor or tar layout), not
        # only because the source changed: either way it is never used.
        maybe = (
            " (the rebuild may not reproduce GitLab's archive bytes, or the"
            " Git objects differ from the archived source)"
            if route == GITLAB_GIT_ROUTE
            else ""
        )
        raise SourceFetchError(
            route
            + " source SHA512 mismatch against the APKBUILD sha512sums row"
            + maybe
            + "; no alternate on wrong bytes",
            attempts,
            origin=origin,
            filename=filename,
            integrity=True,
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


# enhancedchannelmanager-ljqo4: the aports store is a blob:none partial
# clone, so ``git show`` and ``git archive`` fetch each recipe's blobs from
# github.com lazily, one network round trip per source group; one of those
# failed on the ARM64 build of run 50375860488. A git command whose stderr
# names a network failure (and no identity failure) is rerun up to
# GIT_ATTEMPTS times with the source backoff, each attempt's timeout and
# every wait bounded by GIT_BUDGET_SECONDS per command. Measured on CI, the
# initial fetch of every commit takes about 4s and each lazy fetch about 1s.
# Retrying cannot weaken integrity: git verifies every object id as it
# stores it, only the successful attempt's stdout is returned, and
# bind_git_recipe and recipe_tree still check the commit, trees and archive
# against the signed index.
GIT_ATTEMPTS = 4
GIT_ATTEMPT_TIMEOUT_SECONDS = 120.0
GIT_BUDGET_SECONDS = 300.0
GIT_STDERR_SHOWN = 1500
_GIT_TRANSIENT = re.compile(
    r"could not fetch \S+ from promisor remote"
    r"|could not resolve host"
    r"|failed to connect to"
    r"|connection (?:reset|refused|timed out)"
    r"|operation timed out"
    r"|the remote end hung up unexpectedly"
    r"|early eof"
    r"|rpc failed"
    r"|unexpected disconnect while reading sideband packet"
    r"|http/2 stream \d+ was not closed cleanly"
    r"|gnutls_handshake\(\) failed"
    r"|ssl_error_syscall"
    r"|the requested url returned error: (?:408|418|425|429|5\d\d)\b",
    re.IGNORECASE,
)
_GIT_FATAL = re.compile(
    r"certificate"
    r"|the requested url returned error: (?!408\b|418\b|425\b|429\b|5\d\d\b)\d{3}"
    r"|authentication failed"
    r"|repository '[^']*' not found"
    r"|not our ref",
    re.IGNORECASE,
)


def git_failure_is_transient(stderr: bytes) -> bool:
    """True only for a network failure with no identity/refusal signal."""
    text = stderr.decode("utf-8", "replace")
    return bool(_GIT_TRANSIENT.search(text)) and not _GIT_FATAL.search(text)


def _git_tail(stderr: bytes) -> str:
    return _one_line(stderr[-GIT_STDERR_SHOWN:].decode("utf-8", "replace"))


def git_command(
    repo: Path,
    args: list[str],
    env: dict[str, str],
    log: Path,
    *,
    origin: str = GIT_ORIGIN,
    deadline: float | None = None,
) -> bytes:
    """Run one git command under the network retry policy.

    Bounded by GIT_BUDGET_SECONDS, or by ``deadline`` when that is sooner
    (the gitlab-git-archive rebuild passes its source's deadline).
    """
    command = ["git", "-C", str(repo), *args]
    budget_end = _now() + GIT_BUDGET_SECONDS
    deadline = budget_end if deadline is None else min(budget_end, deadline)
    shown = "git " + " ".join(args)
    for attempt in range(1, GIT_ATTEMPTS + 1):
        timeout = min(GIT_ATTEMPT_TIMEOUT_SECONDS, deadline - _now())
        try:
            result = subprocess.run(
                command, check=False, capture_output=True, env=env, timeout=timeout
            )
            code, stderr = result.returncode, result.stderr
        except subprocess.TimeoutExpired as expired:
            code = None
            stderr = (expired.stderr or b"") + (
                f"timed out after {timeout:.0f}s\n".encode()
            )
        with log.open("ab") as output:
            output.write((json.dumps(command) + "\n").encode())
            output.write(stderr)
            output.write(("exit=" + str(code) + "\n").encode())
        if code == 0:
            return result.stdout
        transient = code is None or git_failure_is_transient(stderr)
        if not transient:
            raise InputError(
                "exact original Git object retrieval failed; see "
                + str(log)
                + ": "
                + shown
                + ": "
                + _git_tail(stderr)
            )
        wait = source_backoff(attempt, InputError(shown))
        if attempt == GIT_ATTEMPTS or _now() + wait + SOURCE_MIN_REQUEST_SECONDS > deadline:
            raise GitFetchError(
                "exact original Git object retrieval failed after "
                + str(attempt)
                + " attempts; see "
                + str(log)
                + ": "
                + shown
                + " (origin "
                + origin
                + "): "
                + _git_tail(stderr)
            )
        with log.open("ab") as output:
            output.write(
                f"retry {attempt}/{GIT_ATTEMPTS - 1} in {wait:.1f}s\n".encode()
            )
        print(
            f"transient Git fetch failure: {shown} (attempt {attempt}/"
            f"{GIT_ATTEMPTS}); retry in {wait:.1f}s",
            flush=True,
        )
        time.sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


# enhancedchannelmanager-k0fcq: GitLab's anti-bot proxy (go-away; 418 is the
# status it serves with a challenge page) refused the apk-tools 3.0.13 archive
# URL to some GitHub runners. On 2026-12-18 eight AMD64 builds failed on it
# while distfiles lacked the tarball (it arrived 2026-12-19 01:00Z): every
# request from a refused runner got 418, ten retries over two builds and none
# recovered, while every passing runner got 200 at once. Waiting longer on the
# same runner is therefore not the fix. GitLab builds an archive URL as
# ``git archive --format=tar --prefix=<project>-<ref>/ <ref> | gzip -c -n``;
# that pipeline over the v3.0.13 tag fetched from the project's Git URL on the
# same host reproduced the recipe's sha512 byte for byte (GNU gzip and BusyBox
# gzip alike). So when the upstream-fallback route fails transiently on a
# gitlab.alpinelinux.org archive URL, the archive is rebuilt that way from the
# exact Git objects. Nothing is trusted on the strength of Git alone: the
# rebuilt bytes must equal the signed recipe's sha512sums row like every other
# route's, and a mismatch is an integrity failure. A refusal on the upstream
# route (any other 4xx) is never rebuilt.
GITLAB_GIT_ROUTE = "gitlab-git-archive"
GITLAB_HOST = "gitlab.alpinelinux.org"
_GITLAB_SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
_GITLAB_ARCHIVE_PATH = re.compile(
    r"/((?:" + _GITLAB_SEGMENT + r"/)+)(" + _GITLAB_SEGMENT + r")/-/archive/("
    + _GITLAB_SEGMENT + r")/(" + _GITLAB_SEGMENT + r")\.tar\.gz"
)
def gitlab_archive_route(url: str, filename: str) -> dict | None:
    """The Git repository, ref and prefix behind an Alpine GitLab archive URL.

    None unless ``url`` is exactly ``https://gitlab.alpinelinux.org/<namespace>
    /<project>/-/archive/<ref>/<project>-<ref>.tar.gz`` and ``filename`` is its
    last segment: no other host, port, userinfo, query or fragment, and no
    ref git could read as an option or a range.
    """
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != GITLAB_HOST
        or parts.query
        or parts.fragment
        or url != "https://" + GITLAB_HOST + parts.path
    ):
        return None
    match = _GITLAB_ARCHIVE_PATH.fullmatch(parts.path)
    if match is None:
        return None
    namespace, project, ref, stem = match.groups()
    if ".." in ref or stem != project + "-" + ref or filename != stem + ".tar.gz":
        return None
    return {
        "repository": "https://" + GITLAB_HOST + "/" + namespace + project + ".git",
        "ref": ref,
        "prefix": stem + "/",
    }


# The rebuild's git may only speak HTTPS and never follows a redirect, the
# same policy as the urllib routes (which also refuse non-HTTPS hops).
# Overridable only so a test can serve a fixture over file://.
GITLAB_GIT_PROTOCOL = "https"


def _gitlab_git_config() -> list[str]:
    return [
        "-c", "http.followRedirects=false",
        "-c", "protocol.allow=never",
        "-c", "protocol." + GITLAB_GIT_PROTOCOL + ".allow=always",
    ]


class RebuildStepError(InputError):
    """A local rebuild step stopped for a reason that is not the network.

    ``outcome`` names it in the build log: ``local step timed out``,
    ``archive over the size cap`` or ``budget spent``. None of these is a
    reason for an automatic rerun.
    """

    def __init__(self, message: str, outcome: str):
        super().__init__(message)
        self.outcome = outcome


def _rebuild_outcome(error: BaseException) -> str:
    if isinstance(error, GitFetchError):
        return "network failure"
    if isinstance(error, RebuildStepError):
        return error.outcome
    return "refused"


def _bounded_step(
    command: list[str],
    *,
    env: dict[str, str] | None,
    deadline: float,
    step: str,
    stdin=None,
    output: Path | None = None,
    cap: int = MAX_SOURCE_BYTES,
) -> bytes:
    """Run one local rebuild step, killed at ``deadline`` or past ``cap``.

    Stdout is streamed to a fresh ``output`` file, or returned when there is
    none; more than ``cap`` bytes stops the step. Stderr goes to a temporary
    file and is named on failure.
    """
    remaining = deadline - _now()
    if remaining <= 0:
        raise RebuildStepError(
            step + ": not started, the per-source fetch budget is spent",
            "budget spent",
        )
    fired = threading.Event()
    oversized = False
    chunks = []
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            command,
            stdin=stdin if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            env=env,
        )

        def stop() -> None:
            fired.set()
            process.kill()

        timer = threading.Timer(remaining, stop)
        timer.start()
        try:
            with output.open("xb") if output is not None else contextlib.nullcontext() as sink:
                size = 0
                while data := process.stdout.read(1024 * 1024):
                    size += len(data)
                    if size > cap:
                        oversized = True
                        process.kill()
                        break
                    if sink is None:
                        chunks.append(data)
                    else:
                        sink.write(data)
            code = process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        errors.seek(0)
        stderr = errors.read()[-GIT_STDERR_SHOWN:]
    if oversized:
        raise RebuildStepError(
            f"{step}: output exceeded the {cap}-byte source size cap",
            "archive over the size cap",
        )
    if fired.is_set():
        raise RebuildStepError(
            f"{step}: still running at the per-source fetch deadline", "local step timed out"
        )
    require(
        code == 0,
        f"{step} of the rebuilt archive failed (exit {code}): "
        + _one_line(stderr.decode("utf-8", "replace")),
    )
    return b"".join(chunks)


def reconstruct_gitlab_archive(
    route: dict,
    target: Path,
    *,
    work: Path,
    env: dict[str, str],
    log: Path,
    deadline: float,
) -> dict:
    """Rebuild a GitLab archive into a fresh ``target`` from its Git objects.

    The ref is fetched shallow over HTTPS only, with no redirect and no
    submodule, into a fresh bare store under ``work``; the fetched commit is
    archived under the route's prefix and compressed with ``gzip -c -n``,
    GitLab's own pipeline. Every step ends by ``deadline``, what is left of
    the source's budget; the archive is capped at MAX_SOURCE_BYTES. The
    store is removed afterwards, whatever the outcome. The caller checks
    the digest.
    """
    require(
        not target.exists() and not target.is_symlink(),
        "fresh rebuilt archive destination required",
    )
    if deadline - _now() < SOURCE_MIN_REQUEST_SECONDS:
        raise RebuildStepError(
            "rebuild not started: the per-source fetch budget is spent", "budget spent"
        )
    store = Path(tempfile.mkdtemp(prefix="gitlab-archive-", dir=work))
    try:
        config = _gitlab_git_config()
        _bounded_step(
            ["git", "init", "--bare", "-q", str(store)], env=env, deadline=deadline, step="init"
        )
        origin = route["repository"]
        git_command(
            store,
            [
                *config,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--depth=1",
                origin,
                route["ref"],
            ],
            env,
            log,
            origin=origin,
            deadline=deadline,
        )
        git = ["git", "-C", str(store), *config]
        commit = (
            _bounded_step(
                [*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                env=env,
                deadline=deadline,
                step="rev-parse",
            )
            .decode()
            .strip()
        )
        require(re.fullmatch(r"[0-9a-f]{40}", commit) is not None, "fetched ref is not a commit")
        tar = store / "archive.tar"
        _bounded_step(
            [*git, "archive", "--format=tar", "--prefix=" + route["prefix"], commit],
            env=env,
            deadline=deadline,
            step="archive",
            output=tar,
        )
        with tar.open("rb") as source:
            _bounded_step(
                ["gzip", "-c", "-n"],
                env=env,
                deadline=deadline,
                step="gzip",
                stdin=source,
                output=target,
            )
    finally:
        shutil.rmtree(store, ignore_errors=True)
    return {
        "url": origin,
        "ref": route["ref"],
        "prefix": route["prefix"],
        "commit": commit,
        "status": None,
        "size": target.stat().st_size,
        "sha256": sha256(target),
        "transport_retries": [],
    }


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
                        git={"work": work, "env": env, "log": log},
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
    try:
        record = prepare(
            args.runtime_inventory.absolute(),
            args.architecture,
            args.output_dir.absolute(),
            args.work_dir.absolute(),
            args.receipt_file.absolute(),
        )
    except Exception as exc:
        line = failure_error_line(exc)
        if line is not None:
            print(line, flush=True)
        raise
    print(
        json.dumps(
            {"status": record["status"], "result": record["result"]}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()
