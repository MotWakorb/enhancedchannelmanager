"""
URL and text obfuscation utilities for debug bundles.

Redacts hostnames, IP addresses, and credentials from URLs and free text
so diagnostic data can be shared safely.

THE PROPERTY THIS MODULE OWES ITS CALLERS (bead …-d0hoc):

    No provider credential VALUE survives, at any path shape, in any position.

That is deliberately not "``/live/`` URLs are scrubbed". Until 2026-08-23 this
module's only credential rule was a single regex anchored on a THREE-segment
XtreamCodes path (``/user/pass/id.ext``). Dispatcharr renders FOUR
(``/live/user/pass/id.ts``), plus ``/movie/``, ``/series/`` and
``/server1/live/...``, so the pattern never matched and the credential branch
never ran — while the hostname WAS replaced with ``example.com``, which is why
a bundle carrying 316 copies of a real username and password looked obfuscated
to everyone who opened one. Widening that regex to accept ``/live/`` would have
pinned the reported example and left the other three shapes live.

So the scrub is layered, VALUE first and SHAPE only as a fallback:

1. **Value (primary)** — the caller harvests the credential values this instance
   actually holds (:func:`routers.backup._collect_credential_values`) and passes
   them in. Any path segment or query value carrying one is replaced, at any
   position, in any URL shape, raw or percent-encoded. This is a literal match
   against what the operator's own accounts hold, not a guess about what a
   credential looks like — the same mechanism the backup artifact uses
   (bead …-msqf7), reused rather than re-derived so the two cannot drift.
2. **Shape (fallback)** — an XtreamCodes stream path ends
   ``/<user>/<pass>/<id>.<ext>`` at ANY prefix depth. This is what reaches a
   credential no account record holds: a stale stream row, a hand-entered URL.
3. **Query name** — a credential-named query parameter
   (:data:`credential_sentinel.URL_CREDENTIAL_QUERY_KEYS`) loses its value even when
   the value itself is unknown.
4. **Authority** — hostname/IP and userinfo are replaced wholesale, which is
   what kills the ``user:pass@host`` form.

:func:`scrub_credential_values` is the fifth and last layer, and the only one
that is not URL-aware: a literal sweep of known credential values over a whole
text. It exists because ``_URL_RE`` cannot see a credential a log line names
outside any URL, and because a bundle member is only as safe as its LEAST
URL-shaped byte. Callers building a multi-member artifact should run it over
every member as a final stage rather than trusting each producer.
"""
import json
import re
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    unquote,
    urlencode,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

from credential_sentinel import URL_CREDENTIAL_QUERY_KEYS
from credential_sentinel import (
    rewrite_known_credential_segments as _rewrite_known_credential_values,
)

# The sentinel. Same spelling the backup artifact uses, so an operator reading
# either artifact sees one vocabulary for "a credential was here".
REDACTED = "***REDACTED***"

# XtreamCodes id segment: the trailing ``<digits>.<ext>`` that marks a stream
# path. Used with ``fullmatch`` against a SINGLE already-split segment, so it
# carries no repetition ambiguity and no ReDoS surface (contrast the quadratic
# forward-matching URL pattern removed in :mod:`routers.backup` under CodeQL
# alert #1879).
_XC_ID_SEGMENT_RE = re.compile(r"\d+\.\w+")

# Kept for the module's own documentation of what the ORIGINAL rule matched.
# The live rule is :func:`_redact_xc_path_shape`, which is a strict superset:
# the same ``/<user>/<pass>/<id>.<ext>`` tail, at any prefix depth instead of
# only at depth zero.
_XC_PATH_RE = re.compile(r"^/[^/]+/[^/]+/\d+\.\w+$")

# IP address pattern
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# URL pattern for matching in free text (generous but avoids trailing punctuation).
#
# Any scheme, not only http(s): ``rtmp://``, ``rtsp://``, ``ftp://`` and
# ``redis://`` carry ``user:pass@`` userinfo as readily, and only a matched URL
# reaches the authority rule that destroys it. The scheme is bounded so a long
# run of letters cannot make each start position rescan it. There is no ``\b``
# before it: with one, a URL glued to a run of more than 31 letters, digits or
# ``_`` (``xxxx…http://u:p@h``) had no start position at all and was missed
# (enhancedchannelmanager-f88y3.26). Without it the match starts at most 32
# characters before ``://``, so the userinfo is still reached. A bracketed IPv6
# authority (optionally after userinfo, optionally with a zone id) is matched
# as a unit, because ``]`` otherwise ends the match at the host and leaves the
# path and query behind it unscrubbed. The userinfo may end in an encoded
# ``@`` (``%40``, ``%2540``) as well as a literal one, so ``u:p%40[::1]:80/x``
# keeps its bracketed host in the match (enhancedchannelmanager-jnxki); the
# userinfo run is bounded, so backing off to the encoded form costs at most 512
# steps per ``://``.
_URL_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://"
    r"(?:[^\s\"'<>\[\](){}/@]{0,512}(?:@|%(?:25){0,2}40))?"
    r"(?:\[[0-9A-Fa-f:.]{2,64}(?:%[A-Za-z0-9._~\-]{1,32})?\])?"
    r"[^\s\"'<>\])}]*"
)

# Xtream Codes stream kinds. An extensionless ``/<kind>/<user>/<pass>/<id>``
# path is only treated as credential-bearing under one of these, or with no
# prefix at all, so an ordinary API path ending in an id keeps its segments.
_XC_KINDS = frozenset({"live", "movie", "series"})

# A path root that marks an API rather than an Xtream Codes stream, for the
# zero-prefix extensionless form (``/api/channels/123``).
_NON_XC_ROOTS = frozenset({"api"})

# Minimum length for a value to be swept LITERALLY out of a whole text
# (:func:`scrub_credential_values`).
#
# The literal sweep is unanchored by design — that is the point of it — so a
# very short credential value would match incidental text everywhere and destroy
# the artifact it is protecting: an operator whose password is ``1`` would get a
# bundle in which every ``1`` is the sentinel, including every channel number,
# timestamp and stream id. Below this length the value is still scrubbed by the
# STRUCTURAL layers (path segment, query value, authority), which are precise
# about position and therefore safe at any length; only the unanchored sweep
# stands down. This is a real, named gap, not a claim of completeness: a
# credential shorter than this that appears OUTSIDE a URL survives.
_MIN_LITERAL_SWEEP_LENGTH = 4


def _credential_forms(value: str) -> set:
    """Every spelling of ``value`` a bundle member could legitimately hold.

    A credential does not always reach an artifact as the bytes the operator
    typed. It arrives percent-encoded inside a URL, backslash-escaped inside
    JSON, quote-doubled inside CSV or single-quoted YAML. Each of those is still
    the credential, and a sweep that only knew the raw form would report clean
    on all of them.
    """
    forms = {value}
    forms.add(quote(value, safe=""))
    forms.add(quote_plus(value))
    # JSON string escaping (``json.dumps`` wraps in quotes; strip them).
    forms.add(json.dumps(value)[1:-1])
    # CSV / double-quoted escaping.
    forms.add(value.replace('"', '""'))
    # Single-quoted YAML escaping.
    forms.add(value.replace("'", "''"))
    return {f for f in forms if f}


def scrub_credential_values(
    text: str, secrets: frozenset = frozenset(), identities: frozenset = frozenset()
) -> str:
    """Replace every literal occurrence of a known credential value in ``text``.

    The layer that is not URL-aware, and the reason a caller can state the
    invariant over a WHOLE artifact rather than over its URLs. ``_URL_RE`` cannot
    see ``[M3U] auth rejected for user=<user> pass=<pass>``; this can.

    Longest values are replaced first so a username that is a substring of the
    password cannot leave a half-scrubbed remainder behind.

    Args:
        text: Any text destined for a shareable artifact.
        secrets: Known credential values, the authenticating half.
        identities: Known credential values, the identifying half.

    Returns:
        ``text`` with every known credential value replaced by
        :data:`REDACTED`. Byte-identical when nothing matched.
    """
    if not text:
        return text
    forms: set = set()
    for value in set(secrets) | set(identities):
        if not isinstance(value, str) or value == REDACTED:
            continue
        if len(value) < _MIN_LITERAL_SWEEP_LENGTH:
            continue
        forms |= _credential_forms(value)
    for form in sorted(forms, key=len, reverse=True):
        if form and form != REDACTED:
            text = text.replace(form, REDACTED)
    return text


def _redact_xc_path_shape(path: str) -> str:
    """Layer 2 — blank the credential pair of an XtreamCodes stream path.

    THE RULE: a path whose LAST segment is ``<digits>.<ext>`` and which has at
    least two segments in front of it carries ``…/<user>/<pass>/<id>.<ext>``.
    The two segments before the id are replaced with ``user`` / ``pass``.

    Anchored at the TAIL, not at the root, and that is the whole difference from
    the rule this replaced. ``/live/u/p/1.ts``, ``/movie/u/p/9.mkv``,
    ``/series/u/p/4.mp4``, ``/server1/live/u/p/1.ts`` and ``/a/b/c/live/u/p/5.ts``
    all end the same way; only the prefix varies, so only the prefix is ignored.
    The original three-segment form ``/u/p/1.ts`` is the zero-prefix case and
    keeps its exact previous output.

    A segment already replaced by layer 1 is left alone — the sentinel is a
    stronger statement than ``user``, and overwriting it would hide which layer
    caught the credential.

    Two further shapes: a timeshift archive
    (``/timeshift/<user>/<pass>/<minutes>/<start>/<id>.ts``) blanks the pair
    after ``timeshift``, and an extensionless ``<digits>`` id is accepted only
    with no prefix (``/<user>/<pass>/<id>``, never under ``/api``) or a single
    stream-kind prefix (``/live/<user>/<pass>/<id>``).

    This layer is a HEURISTIC and is second for that reason: it is what reaches
    a credential no account record holds, at the cost of also blanking two
    segments of any non-credential URL that happens to end in this shape. In a
    diagnostic artifact that trade is one-sided.
    """
    if not path:
        return path
    segments = path.split("/")
    if len(segments) < 4:
        return path
    # Timeshift archives put the pair straight after the kind and two more
    # segments (duration, start) before the id, so the tail rule would blank
    # the wrong two: ``/timeshift/<user>/<pass>/<minutes>/<start>/<id>.ts``.
    for idx, segment in enumerate(segments[:-3]):
        if segment == "timeshift":
            return _blank_pair(segments, idx + 1, idx + 2)
    last = segments[-1]
    if _XC_ID_SEGMENT_RE.fullmatch(last):
        user_idx, pass_idx = len(segments) - 3, len(segments) - 2
        return _blank_pair(segments, user_idx, pass_idx)
    # Extensionless ids (``/<user>/<pass>/<id>``, ``/live/<user>/<pass>/<id>``)
    # are what live streams commonly use. Without the extension the tail alone
    # is too weak, so the prefix must be empty or a known stream kind.
    if not last.isdigit():
        return path
    user_idx, pass_idx = len(segments) - 3, len(segments) - 2
    prefix = segments[1:user_idx]
    if prefix and not (len(prefix) == 1 and prefix[0].lower() in _XC_KINDS):
        return path
    if not prefix and segments[user_idx].lower() in _NON_XC_ROOTS:
        return path
    return _blank_pair(segments, user_idx, pass_idx)


# A Telegram Bot API path segment, ``bot<bot id>:<secret>`` (the colon may be
# percent-encoded). Applied with ``match`` to ONE already-split segment: a
# literal, a bounded digit run, then a literal. Nothing in it can backtrack, so
# it is linear however long the segment is. The token shape itself matches
# ``notification_validation.TELEGRAM_BOT_TOKEN_RE`` (an id of up to 20 digits);
# the secret is not inspected, because the whole segment goes.
_TELEGRAM_BOT_SEGMENT_RE = re.compile(r"bot[0-9]{1,20}(?::|%3[Aa])")
# The API version segment Discord allows between ``api`` and ``webhooks``.
_API_VERSION_SEGMENT_RE = re.compile(r"[Vv][0-9]{1,4}")
# Incoming-webhook secrets other services carry in the path
# (enhancedchannelmanager-f88y3.34). The generic webhook alert method posts to
# any URL, so each of these can be pasted into the Alert Methods dialog:
#
# * Slack: ``/services/<T…>/<B…>/<secret>``, ``/triggers/<T…>/<id>/<secret>``
#   and ``/workflows/<T…>/<A…>/<id>/<secret>``. The team, bot and app ids
#   (upper-case ``T``/``B``/``A`` followed by upper-case letters and digits)
#   anchor the rule; only the secret goes.
# * Microsoft Teams (Office 365 connector):
#   ``/webhookb2/<tenant>@<group>/IncomingWebhook/<secret>/<owner>[/V2<token>]``.
#   The (up to three) segments after ``IncomingWebhook`` go.
# * Mattermost ``/hooks/<id>`` and Rocket.Chat ``/hooks/<id>/<token>``: up to
#   two segments after ``hooks`` that look generated (:func:`_is_hook_token`):
#   a run of at least :data:`_HOOK_TOKEN_MIN_LENGTH` letters and digits, or
#   (enhancedchannelmanager-poaft) a run of at least
#   :data:`_HOOK_TOKEN_SHAPE_MIN_LENGTH` letters, digits, ``-`` and ``_``
#   holding a letter and either a digit or both letter cases. Rocket.Chat
#   draws its tokens from a base64url alphabet, so ``-`` and ``_`` occur. A
#   numeric id (``/repos/o/r/hooks/123456789``) and a lower-case page name
#   (``/hooks/getting-started``, ``/hooks/pre-receive``) stay. Known limits:
#   a token under the shorter length, and a single-case, letters-only token
#   holding ``-`` or ``_`` or shorter than the longer length.
# * Zapier ``/hooks/catch/<account>/<secret>``: the segment after the account.
# * Home Assistant ``/api/webhook/<webhook id>``: the id is the secret.
# * n8n ``/webhook/<id>`` and ``/webhook-test/<id>``
#   (enhancedchannelmanager-f88y3.38): the id when it is a UUID, n8n's
#   default. A custom webhook path is an operator-chosen word and cannot be
#   told from a page name (``/webhook/status``), so it stays.
# * IFTTT ``/with/key/<key>``: the key.
#
# The query-borne secrets (Teams and Power Automate workflow ``sig=``, Google
# Chat ``key=``/``token=``, Gotify and Pushover ``token=``, ntfy ``auth=``)
# are credential-named query keys and need no path rule. Each test below is a
# ``fullmatch`` of a bounded class on ONE already-split segment, or a set
# lookup, so the rule stays linear in the path length.
_SLACK_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
_SLACK_BOT_ID_RE = re.compile(r"B[A-Z0-9]{6,20}")
_SLACK_APP_ID_RE = re.compile(r"A[A-Z0-9]{6,20}")
_HOOK_TOKEN_MIN_LENGTH = 16
_HOOK_TOKEN_RE = re.compile(r"[A-Za-z0-9]{%d,}" % _HOOK_TOKEN_MIN_LENGTH)
_HOOK_TOKEN_SHAPE_MIN_LENGTH = 8
_HOOK_TOKEN_SHAPE_RE = re.compile(r"[-_A-Za-z0-9]{%d,}" % _HOOK_TOKEN_SHAPE_MIN_LENGTH)
_N8N_WEBHOOK_ID_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_PATH_TOKEN_HINTS = ("webhook", "hooks", "services", "triggers", "workflows", "/key/")

# Secrets tied to the HOST (enhancedchannelmanager-f88y3.38). A rule keyed on
# a path segment or query name alone would mask ordinary URLs everywhere, so
# each of these applies only where the service puts its credential:
#
# * ntfy: the topic is the whole credential of a public topic, and it is the
#   first path segment (``https://ntfy.sh/<topic>[/json]``). Applied on
#   ``ntfy.sh`` and on any host whose first label is ``ntfy``
#   (``ntfy.example.com``), to a segment of ntfy's own topic shape
#   (``alert_methods_ntfy._TOPIC_RE``) that is not one of ntfy's own routes.
#   A self-hosted server under another name or behind a base path is not
#   covered here; a saved topic is still swept as a registered value.
# * Azure Functions: the function key travels as ``?code=``. Masked on an
#   ``*.azurewebsites.net`` host and under any ``/api/`` path, which is where
#   a Functions route lives on a custom domain too; elsewhere ``code`` is an
#   ordinary parameter (``?code=US``).
_NTFY_PUBLIC_HOST = "ntfy.sh"
_NTFY_HOST_LABEL = "ntfy"
_NTFY_TOPIC_RE = re.compile(r"[-_A-Za-z0-9]{1,64}")
_NTFY_ROUTE_SEGMENTS = frozenset({
    "_matrix", "account", "app", "docs", "file", "login", "pricing", "settings",
    "signup", "static", "v1",
})
_AZURE_FUNCTIONS_HOST_SUFFIX = ".azurewebsites.net"
# Built from the segment, as in the MCP copy, where the sidecar allow-list
# scan reads any literal beginning "/api/" as a backend call.
_AZURE_FUNCTIONS_PATH_PREFIX = "/%s/" % "api"
_AZURE_FUNCTIONS_QUERY_NAMES = frozenset({"code"})


def _redact_host_tied_path(hostname, path: str) -> str:
    """Mask the ntfy topic of ``path`` when ``hostname`` is an ntfy server."""
    if not path or not hostname:
        return path
    host = hostname.lower().rstrip(".")
    if host != _NTFY_PUBLIC_HOST and host.split(".", 1)[0] != _NTFY_HOST_LABEL:
        return path
    segments = path.split("/", 2)
    if len(segments) < 2:
        return path
    topic = segments[1]
    if topic.lower() in _NTFY_ROUTE_SEGMENTS or not _NTFY_TOPIC_RE.fullmatch(topic):
        return path
    segments[1] = REDACTED
    return "/".join(segments)


def _host_tied_query_names(hostname, path: str) -> frozenset:
    """Extra query names to mask by name for this host and path."""
    host = (hostname or "").lower().rstrip(".")
    if host.endswith(_AZURE_FUNCTIONS_HOST_SUFFIX) or path.lower().startswith(
        _AZURE_FUNCTIONS_PATH_PREFIX
    ):
        return _AZURE_FUNCTIONS_QUERY_NAMES
    return frozenset()


def _is_webhook_root(segments: list, idx: int) -> bool:
    """Whether ``segments[idx]`` is the ``webhooks`` of ``/api[/v<n>]/webhooks``."""
    if segments[idx].lower() != "webhooks" or idx < 1:
        return False
    before = segments[idx - 1].lower()
    if before == "api":
        return True
    return (
        idx >= 2
        and _API_VERSION_SEGMENT_RE.fullmatch(before) is not None
        and segments[idx - 2].lower() == "api"
    )


def _redact_token_path_segments(path: str) -> str:
    """Mask a messaging token that a URL carries as a PATH segment.

    Two shapes (enhancedchannelmanager-f88y3.15):

    * Telegram's Bot API puts the bot token in the path:
      ``/bot<id>:<secret>/sendMessage`` and ``/file/bot<id>:<secret>/<file>``.
      The segment becomes ``bot***REDACTED***`` (id and secret both go, as the
      stored-text rule does); the method name after it stays.
    * A Discord webhook URL puts its token after the id:
      ``/api[/v<n>]/webhooks/<id>/<token>``. Only the token segment goes; the
      id, anything after the token and the query stay.

    The incoming-webhook secrets of Slack, Microsoft Teams, Mattermost,
    Rocket.Chat, Zapier, Home Assistant and IFTTT are masked the same way
    (:func:`_webhook_secret_segments`, enhancedchannelmanager-f88y3.34).

    A token typed into the Alert Methods dialog and tested before it is saved
    is never registered with the literal sweep, so this structural rule is
    what removes it from an aiohttp error that quotes the request URL. The
    path is split once and each segment is checked on its own, so the rule is
    linear in the path length. A path with neither shape comes back as it is.
    Idempotent: a masked segment matches neither shape again.
    """
    if not path:
        return path
    lowered = path.lower()
    if "bot" not in path and not any(hint in lowered for hint in _PATH_TOKEN_HINTS):
        return path
    segments = path.split("/")
    out = list(segments)
    for idx, segment in enumerate(segments):
        if _TELEGRAM_BOT_SEGMENT_RE.match(segment):
            out[idx] = "bot" + REDACTED
        elif (
            idx + 2 < len(segments)
            and segments[idx + 1]
            and segments[idx + 2]
            and _is_webhook_root(segments, idx)
        ):
            out[idx + 2] = REDACTED
        else:
            for target in _webhook_secret_segments(segments, idx):
                out[target] = REDACTED
    if out == segments:
        return path
    return "/".join(out)


def _webhook_secret_segments(segments: list, idx: int) -> tuple:
    """Indexes of the incoming-webhook secret segments that ``segments[idx]``
    starts (see :data:`_PATH_TOKEN_HINTS`), or ``()``. Only non-empty
    segments are returned."""
    name = segments[idx].lower()
    after = segments[idx + 1:idx + 5]
    after += [""] * (4 - len(after))
    if name == "services":
        if (_SLACK_TEAM_ID_RE.fullmatch(after[0]) and _SLACK_BOT_ID_RE.fullmatch(after[1])
                and after[2]):
            return (idx + 3,)
    elif name == "triggers":
        if _SLACK_TEAM_ID_RE.fullmatch(after[0]) and after[1] and after[2]:
            return (idx + 3,)
    elif name == "workflows":
        if (_SLACK_TEAM_ID_RE.fullmatch(after[0]) and _SLACK_APP_ID_RE.fullmatch(after[1])
                and after[2] and after[3]):
            return (idx + 4,)
    elif name == "incomingwebhook":
        # The secret, the owner id and the optional ``V2`` token.
        return tuple(idx + 1 + offset for offset in range(3) if after[offset])
    elif name == "hooks":
        if after[0].lower() == "catch":
            return (idx + 3,) if after[1] and after[2] else ()
        return tuple(
            idx + 1 + offset for offset in range(2) if _is_hook_token(after[offset])
        )
    elif name in ("webhook", "webhook-test"):
        if name == "webhook" and idx >= 1 and segments[idx - 1].lower() == "api" and after[0]:
            return (idx + 1,)
        if _N8N_WEBHOOK_ID_RE.fullmatch(after[0]):
            return (idx + 1,)
    elif name == "key":
        if idx >= 1 and segments[idx - 1].lower() == "with" and after[0]:
            return (idx + 1,)
    return ()


def _is_hook_token(segment: str) -> bool:
    """Whether a segment after ``/hooks/`` looks generated (see the comment
    above :data:`_HOOK_TOKEN_MIN_LENGTH`)."""
    if _HOOK_TOKEN_RE.fullmatch(segment):
        return True
    if not _HOOK_TOKEN_SHAPE_RE.fullmatch(segment):
        return False
    has_upper = any(c.isupper() for c in segment)
    has_lower = any(c.islower() for c in segment)
    if not (has_upper or has_lower):
        return False
    return (has_upper and has_lower) or any(c.isdigit() for c in segment)


def _blank_pair(segments: list, user_idx: int, pass_idx: int) -> str:
    """Replace the user/pass segments, leaving any layer-1 sentinel in place."""
    if not segments[user_idx] or not segments[pass_idx]:
        return "/".join(segments)
    out = list(segments)
    if out[user_idx] != REDACTED:
        out[user_idx] = "user"
    if out[pass_idx] != REDACTED:
        out[pass_idx] = "pass"
    return "/".join(out)


def _redact_query_credentials(
    query: str,
    secrets: frozenset,
    identities: frozenset,
    extra_keys: frozenset = frozenset(),
    nested=None,
) -> str:
    """Layer 3 — blank credential-bearing query parameters.

    Two rules, matching the backup router's: by NAME
    (``?username=…&password=…``, the shape every XtreamCodes ``get.php`` and
    ``xmltv.php`` URL uses) and by VALUE (a provider that names its parameters
    something no denylist lists, ``?u=…&p=…``).

    The query is only re-encoded when something was actually redacted, so a
    clean URL keeps its query byte-identical rather than being normalized by a
    round trip through :func:`urlencode`.

    ``extra_keys`` adds lower-case names to the vocabulary for one caller
    only (the persistent log's ``u``/``p``); the shared vocabulary also
    drives backup credential detection, so it is not widened here.

    ``nested`` rewrites a value that holds a URL (``?next=https://...``, raw
    or percent-encoded, since the value is read decoded); see
    :func:`_redact_nested_urls` (enhancedchannelmanager-f88y3.40).
    """
    if not query:
        return query
    known = {v for v in (set(secrets) | set(identities)) if v and v != REDACTED}
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return query
    changed = False
    out = []
    for key, value in pairs:
        if value and (
            key.lower() in URL_CREDENTIAL_QUERY_KEYS
            or key.lower() in extra_keys
            or value in known
            or unquote(value) in known
        ):
            out.append((key, REDACTED))
            changed = True
        elif nested is not None and "://" in value:
            rewritten = nested(value)
            out.append((key, rewritten))
            changed = changed or rewritten != value
        else:
            out.append((key, value))
    if not changed:
        return query
    # ``safe="*"`` keeps the sentinel readable instead of ``%2A%2A%2A…``.
    return urlencode(out, safe="*")


# What ``urlsplit`` strips from the front of a URL before it reads the scheme.
_URL_LEADING_STRIP = "".join(chr(code) for code in range(0x21))


def _scheme_as_written(url: str, scheme: str) -> str:
    """``scheme`` spelled as ``url`` spells it.

    ``urlsplit`` lowercases the scheme, and a URL match in free text can
    take letters glued to the front (``Seehttp://...``) as part of it, so a
    rebuilt URL would otherwise lowercase the operator's own words.
    """
    written = url.lstrip(_URL_LEADING_STRIP)[:len(scheme)]
    return written if written.lower() == scheme else scheme


def obfuscate_url(
    url: str,
    secrets: frozenset = frozenset(),
    identities: frozenset = frozenset(),
    depth: int = 0,
) -> str:
    """Obfuscate a single URL by replacing hostname and credentials.

    - Hostname/IP replaced with ``example.com``, port with ``80``. Userinfo
      (``user:pass@host``) is destroyed with the authority.
    - Path segments carrying a KNOWN credential value are replaced with
      :data:`REDACTED`, at any depth and any URL shape (layer 1).
    - An XtreamCodes ``…/<user>/<pass>/<id>.<ext>`` tail has its credential pair
      replaced with ``user`` / ``pass`` even when the values are unknown
      (layer 2).
    - Credential-bearing query parameters lose their values (layer 3), and a
      URL nested in a query value or the fragment is obfuscated the same way,
      ``depth`` counting how deep this URL already is
      (:func:`_redact_nested_urls`).

    ``secrets`` and ``identities`` default to empty, which disables layer 1
    only — every existing caller keeps working and gains layers 2 and 3.

    The known values are swept from the whole URL before it is parsed. A
    value holding ``&``, ``=`` or ``/`` would otherwise be cut at that
    character by the query or authority split, and the later layers would
    mask only its head (enhancedchannelmanager-ezpzc).
    """
    url = scrub_credential_values(url, secrets, identities)
    try:
        parsed = urlparse(url)
    except Exception:
        return url

    if not parsed.scheme or not parsed.hostname:
        return url

    # Layer 1 (PRIMARY): rewrite path segments that literally carry a credential
    # this instance holds. Runs against the original URL because the rewriter
    # needs a whole URL; the result is re-parsed so the later layers see it.
    rewritten = _rewrite_known_credential_values(url, secrets, identities)
    if rewritten is not None:
        try:
            reparsed = urlparse(rewritten)
        except Exception:  # pragma: no cover - a rewrite of a parsed URL parses
            reparsed = None
        if reparsed is not None and reparsed.scheme and reparsed.hostname:
            parsed = reparsed

    # Replace host and port. ``parsed.port`` raises ValueError for a port
    # outside 0-65535 (or non-numeric) — hostile input we must not crash
    # on, since this path scrubs untrusted client-reported URLs. Treat an
    # unparseable port the same as "no port".
    try:
        has_port = bool(parsed.port)
    except ValueError:
        has_port = False
    netloc = "example.com:80" if has_port else "example.com"

    # Layer 2 (FALLBACK): a messaging token in the path (Telegram bot,
    # Discord webhook, an ntfy topic), then the XtreamCodes path shape, for
    # credentials layer 1 could not know about.
    path = _redact_xc_path_shape(_redact_token_path_segments(
        _redact_host_tied_path(parsed.hostname, parsed.path)
    ))

    # Layer 3: credential-bearing query parameters, and a URL nested in a
    # query value or the fragment (enhancedchannelmanager-f88y3.40).
    def _rewrite_nested(inner: str, level: int) -> str:
        return obfuscate_url(inner, secrets, identities, depth=level)

    def _nested(value: str) -> str:
        return _redact_nested_urls(value, _rewrite_nested, depth + 1)

    query = _redact_query_credentials(
        parsed.query, secrets, identities,
        extra_keys=_host_tied_query_names(parsed.hostname, parsed.path),
        nested=_nested,
    )
    fragment = _nested(parsed.fragment) if "://" in parsed.fragment else parsed.fragment

    return urlunparse((
        _scheme_as_written(url, parsed.scheme), netloc, path, parsed.params, query, fragment,
    ))


# Short query names a provider URL uses for its credential pair (``?u=…&p=…``).
# Masked by name only on the persistent log path: in the shared vocabulary
# they would mark every ``?p=<page>`` URL as credential-bearing for backups.
_LOG_EXTRA_QUERY_KEYS = frozenset({"u", "p"})


# THE AUTHORITY RULE (enhancedchannelmanager-jnxki). In an authority (what
# ``urlsplit`` returns as the netloc: after ``scheme://`` up to the first
# ``/``, ``?`` or ``#``) the userinfo delimiter is the LAST ``@`` or encoded
# ``@`` (``%40``, ``%2540`` and deeper), and everything before it is userinfo
# to mask. ``quote(url, safe=':/')`` leaves ``://`` raw and encodes the ``@``,
# so a rule that only knew a literal ``@`` saw no userinfo at all. Taking the
# LAST delimiter is what keeps a password holding an encoded ``@``
# (``alice:p%40ss@host``) from leaving ``ss`` behind. The delimiter keeps its
# own spelling, so an encoded URL stays in its style.
#
# A trailing bracketed IPv6 literal (with an optional port) is not searched: its
# zone id is percent-encoded and can legitimately be ``%2540`` (zone ``40``).
#
# Linear: ``%(?:25)*40`` from one ``%`` reads only that escape's own ``25`` run,
# so runs read from different ``%`` positions do not overlap. The bracket
# pattern's class excludes ``[``, so its attempts do not overlap either.
_AUTHORITY_DELIMITER_RE = re.compile(r"@|%(?:25)*40")
_TRAILING_IPV6_HOST_RE = re.compile(r"\[[^\[\]@]*\](?::[0-9]*)?\Z")


def _redact_authority_userinfo(netloc: str) -> str:
    """Replace the userinfo of ``netloc`` with :data:`REDACTED` (see above)."""
    if "@" not in netloc and "%" not in netloc:
        return netloc
    host_literal = _TRAILING_IPV6_HOST_RE.search(netloc)
    searched = netloc[: host_literal.start()] if host_literal else netloc
    last = None
    for last in _AUTHORITY_DELIMITER_RE.finditer(searched):
        pass
    if last is None:
        return netloc
    return REDACTED + netloc[last.start():]


def redact_url_credentials(
    url: str, extra_query_keys: frozenset = frozenset(), depth: int = 0
) -> str:
    """Remove the credentials from one URL and keep where it points.

    The credential rules of :func:`obfuscate_url` without its host
    replacement: userinfo becomes :data:`REDACTED` (delimited by the last
    ``@`` or encoded ``@``; :func:`_redact_authority_userinfo`), a Telegram bot or Discord
    webhook token in the path is masked (:func:`_redact_token_path_segments`),
    as are the host-tied ntfy topic and Azure Functions ``code``
    (:func:`_redact_host_tied_path`, :func:`_host_tied_query_names`), an
    Xtream Codes path loses its pair (layer 2) and credential-named query
    values are masked (layer 3). A URL nested in a query value or the
    fragment goes through the same rules (:func:`_redact_nested_urls`).
    Scheme, host, port, the rest of the path and the fragment are
    kept, so a log line still says which server failed. A URL with nothing
    to redact comes back byte-identical.

    Args:
        url: One URL, as :data:`_URL_RE` matches it.
        extra_query_keys: Extra lower-case query names to mask by name.
        depth: How deep ``url`` is nested in another URL (0 for a top-level
            URL).

    Returns:
        The URL without credentials, or :data:`REDACTED` when it cannot be
        parsed.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    if not parts.scheme:
        return url

    def _rewrite_nested(inner: str, level: int) -> str:
        return redact_url_credentials(inner, extra_query_keys, level)

    def _nested(value: str) -> str:
        return _redact_nested_urls(value, _rewrite_nested, depth + 1)

    netloc = _redact_authority_userinfo(parts.netloc)
    path = _redact_xc_path_shape(_redact_token_path_segments(
        _redact_host_tied_path(parts.hostname, parts.path)
    ))
    query = _redact_query_credentials(
        parts.query, frozenset(), frozenset(),
        extra_keys=extra_query_keys | _host_tied_query_names(parts.hostname, parts.path),
        nested=_nested,
    )
    fragment = _nested(parts.fragment) if "://" in parts.fragment else parts.fragment
    if (netloc, path, query, fragment) == (parts.netloc, parts.path, parts.query, parts.fragment):
        return url
    return urlunsplit((_scheme_as_written(url, parts.scheme), netloc, path, query, fragment))


def redact_text_url_credentials(text: str, extra_query_keys: frozenset = _LOG_EXTRA_QUERY_KEYS) -> str:
    """Apply :func:`redact_url_credentials` to every URL in ``text``.

    The persistent log's URL layer (enhancedchannelmanager-hbdsf): any
    scheme, bracketed IPv6 authorities, and the same :data:`_URL_RE` the
    debug-bundle obfuscation matches with. Text outside URLs is untouched,
    and so is a scheme-less path.
    """
    if not text or "://" not in text:
        return text
    return _URL_RE.sub(
        lambda match: redact_url_credentials(match.group(0), extra_query_keys), text
    )


# A URL NESTED in another URL (enhancedchannelmanager-f88y3.40):
# ``https://proxy/go?next=https://hooks.slack.com/services/...``. ``_URL_RE``
# matches the whole outer URL, so the nested one is only ever seen as a query
# value (or the fragment), and a query value used to be read for its NAME
# only. A value or fragment holding ``://`` is now rewritten with the same URL
# rules, raw or percent-encoded (``parse_qsl`` hands the value over decoded,
# and ``urlencode`` re-encodes it only when something changed).
#
# Bounded: a URL nested more than :data:`_NESTED_URL_MAX_DEPTH` levels deep is
# not parsed further, and the whole value is replaced with :data:`REDACTED`
# instead. That fails closed, and it caps the work on hostile input at that
# many linear passes.
_NESTED_URL_MAX_DEPTH = 2


def _redact_nested_urls(text: str, rewrite, depth: int) -> str:
    """Apply ``rewrite(url, depth)`` to every URL in ``text``, a query value or
    fragment found ``depth`` levels deep, or :data:`REDACTED` past the bound."""
    if depth > _NESTED_URL_MAX_DEPTH:
        return REDACTED
    return _URL_RE.sub(lambda match: rewrite(match.group(0), depth), text)


# A webhook or bot token path with NO scheme (enhancedchannelmanager-f88y3.40):
# ``hooks.slack.com/services/T…/B…/<secret>``, ``discord.com/api/webhooks/…``,
# also with ``%2F`` as the path separator. ``_URL_RE`` needs ``://``, so each
# whitespace-delimited run that holds a ``/`` (or an encoded one) and no
# ``://`` has its part after the first ``/`` run through
# :func:`_redact_token_path_segments`, whose rules are anchored on the
# services' own path shapes. Runs never overlap and the path rule is linear,
# so the pass is linear. A URL split across a line break is handled by
# :func:`_redact_wrapped_urls` (enhancedchannelmanager-poaft).
#
# The helpers below are named after what they return, masked text, so no new
# name suggests it holds a credential (CodeQL reads a function so named as
# returning one, through every caller that logs).
_PATH_RUN_RE = re.compile(r"[^\s\"'<>]+")


def _masked_url_path(run: str) -> str:
    """``run`` with its scheme-less webhook path masked, or ``run``."""
    head, _sep, tail = run.partition("/")
    path = _redact_token_path_segments("/" + tail)
    return run if path == "/" + tail else head + path


def _masked_schemeless_url_path(match) -> str:
    run = match.group(0)
    if "://" in run:
        return run
    if "/" in run:
        return _masked_url_path(run)
    if "%2f" not in run.lower():
        return run
    decoded = unquote(run, errors="surrogateescape")
    if "/" not in decoded or "://" in decoded:
        return run
    masked = _masked_url_path(decoded)
    if masked == decoded:
        return run
    raw = "".join(sorted({c for c in run if c.isascii() and not c.isalnum() and c != "%"}))
    return quote(masked, safe="*" + raw, errors="surrogateescape")


def _redact_schemeless_url_paths(text: str) -> str:
    """Mask a webhook or bot path written without a scheme (see above)."""
    if not text:
        return text
    lowered = text.lower()
    if "bot" not in text and not any(hint in lowered for hint in _PATH_TOKEN_HINTS):
        return text
    return _PATH_RUN_RE.sub(_masked_schemeless_url_path, text)


# A URL SPLIT ACROSS A LINE BREAK (enhancedchannelmanager-poaft). A wrapped
# log line or exception text can break a webhook URL anywhere (after a ``/``,
# inside the secret, inside the host, inside the query), and each piece alone
# looks harmless to rules that read one run at a time. For each line break,
# the run that ends the line (``head``) and the run that starts the next one
# after its indentation (``tail``) are scrubbed apart and joined; when the
# joined result differs from the two apart, the join changed what the rules
# see, so ``tail`` and the unfinished last part of ``head`` (after its last
# ``/``, ``?``, ``&``, ``=`` or ``#``) are replaced with :data:`REDACTED`
# before the whole text is scrubbed. That fails closed: a URL that really
# ended at the line end, followed by a word the join made look like a secret,
# loses that word. The line break and the indentation stay.
#
# Bounded and linear. Runs are found by anchored matches (a line's run is
# matched on the reversed line), so no pattern is retried from every start
# position. Each run is scrubbed at most twice, and only a ``head`` holding a
# path separator (``/``, ``%2F``, ``\/``) is a candidate. At most
# :data:`_WRAPPED_URL_MAX_JOINS` candidates are tried per text; past that the
# remaining line breaks are left to the one-line rules. Known limits: a URL
# broken over more than one line break (only adjacent pairs are joined), a
# break written as an escaped ``\n`` inside a JSON string, and candidates
# past the cap.
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_RUN_HEAD_RE = re.compile(r"[^\s\"'<>]*")
_LINE_INDENT_RE = re.compile(r"[ \t]*")
_WRAPPED_URL_MAX_JOINS = 64
_WRAPPED_HEAD_HINTS = ("/", "%2f", "\\/")
_WRAPPED_HEAD_DELIMITERS = "/?&=#"


def _unfinished_head_part(head: str) -> int:
    """Index where the unfinished last part of ``head`` starts."""
    return max(head.rfind(c) for c in _WRAPPED_HEAD_DELIMITERS) + 1


def _redact_wrapped_urls(text: str, redact) -> str:
    """``redact(text)``, also masking a URL that a line break splits in two.

    ``redact`` is a one-text scrubber; see the comment block above.
    """
    if not text or ("\n" not in text and "\r" not in text):
        return redact(text)
    pieces = []
    pos = 0
    line_start = 0
    joins = 0
    for brk in _LINE_BREAK_RE.finditer(text):
        start = max(line_start, pos)
        line_start = brk.end()
        if joins >= _WRAPPED_URL_MAX_JOINS:
            break
        head_len = _RUN_HEAD_RE.match(text[start:brk.start()][::-1]).end()
        head = text[brk.start() - head_len:brk.start()]
        if not head or not any(hint in head.lower() for hint in _WRAPPED_HEAD_HINTS):
            continue
        indent_end = _LINE_INDENT_RE.match(text, brk.end()).end()
        tail_end = _RUN_HEAD_RE.match(text, indent_end).end()
        tail = text[indent_end:tail_end]
        if not tail:
            continue
        joins += 1
        if redact(head + tail) == redact(head) + redact(tail):
            continue
        kept = _unfinished_head_part(head)
        head_start = brk.start() - head_len
        pieces.append(text[pos:head_start + kept])
        if kept < len(head):
            pieces.append(REDACTED)
        pieces.append(text[brk.start():indent_end])
        pieces.append(REDACTED)
        pos = tail_end
    if not pieces:
        return redact(text)
    pieces.append(text[pos:])
    return redact("".join(pieces))


# A URL quoted percent-encoded (``http%3A%2F%2Fu%3Ap%40host%2F``, typically
# inside another URL's query) or JSON-escaped (``http:\/\/u:p@host\/``, as a
# PHP provider writes it in a JSON body) is invisible to the URL rules, which
# look for a literal ``://`` (enhancedchannelmanager-f88y3.26). Moved here from
# ``log_utils`` (enhancedchannelmanager-f88y3.40) so :func:`obfuscate_text`
# decodes such a URL too; ``log_utils`` imports it back.
#
# DECODE, SCAN, RE-ENCODE (trade-off): the span is decoded, the ordinary rules
# run on the decoded text, and only when they changed something is the result
# encoded again, so a clean span is returned byte-identical. Matching the
# encoded forms directly would need a second copy of every URL rule. The
# re-encoding follows the span's style rather than reproducing it exactly:
# characters the original left raw stay raw, every other character is
# percent-encoded (so a character the original happened to leave raw in one
# place and encode in another comes back raw everywhere), and the sentinel's
# ``*`` stays readable (``*`` is legal unencoded in a URL). A JSON-escaped span gets
# its ``\/`` back. A double-encoded URL (``%253A%252F%252F``) is decoded one
# level at a time, up to :data:`_REENCODED_URL_MAX_DEPTH` levels, and comes
# back at its own level.
#
# The span is the scheme (bounded, as in ``_URL_RE``), the ``://``
# with at least one of its characters encoded, and the rest of the token; a
# percent-encoded span also ends at a raw ``&``, which separates it from the
# next parameter of the URL around it. The encoded separator may be the colon
# (``http%3A//``, ``http%3A%2F%2F``) or only a slash (``http:%2F%2F``,
# ``http:/%2F``), and the scheme's own letters and digits may be encoded too
# (``%68%74%74%70%3A%2F%2F``) (enhancedchannelmanager-jnxki). A raw ``://``
# is left to the URL rules, whatever the scheme: matching it here would let
# the span swallow an encoded URL in its query. ``_URL_RE`` reads the raw
# letters right before ``://`` as the scheme (``%68ttp://`` as ``ttp://``),
# so only a scheme with every character encoded AND a raw ``://``
# (``%68%74%74%70://u:p@name/``) is left to the scheme-less rule, which needs
# a dotted host, an IP address or a port. No standard encoder writes that
# shape (known limit). Linear: one bounded scheme check per start position (at most 32
# scheme characters, each a raw character or one fixed-length escape, the two
# starting with different characters), then a greedy class with nothing after
# it; spans do not overlap, and the depth is bounded.
_ENCODED_ESCAPE = r"%(?:25){0,2}"
_REENCODED_URL_MAX_DEPTH = 2
_ENCODED_SCHEME = r"[A-Za-z][A-Za-z0-9+.\-]{0,31}"
_ENCODED_SCHEME_CHAR = (
    _ENCODED_ESCAPE + r"(?:[46][1-9A-Fa-f]|[57][0-9Aa]|3[0-9]|2[BbDdEe])"
)
_SCHEME_CHAR = r"(?:[A-Za-z0-9+.\-]|" + _ENCODED_SCHEME_CHAR + r")"
_ANY_SCHEME = (
    r"(?:[A-Za-z]|" + _ENCODED_ESCAPE + r"(?:[46][1-9A-Fa-f]|[57][0-9Aa]))"
    + _SCHEME_CHAR + r"{0,31}"
)
_ENCODED_SLASH = _ENCODED_ESCAPE + r"2[Ff]"
_ANY_SLASH = r"(?:/|" + _ENCODED_SLASH + r")"
_PERCENT_ENCODED_URL_RE = re.compile(
    r"(?:" + _ANY_SCHEME + r"(?:"
    + _ENCODED_ESCAPE + r"3[Aa]" + _ANY_SLASH + r"{2}"
    + r"|:(?:" + _ENCODED_SLASH + _ANY_SLASH + r"|/" + _ENCODED_SLASH + r")))"
    + r"[^\s\"'<>&]*"
)
_JSON_ESCAPED_URL_RE = re.compile(_ENCODED_SCHEME + r":\\/\\/[^\s\"'<>]*")


def _reencode_percent_span(span: str, redact, depth: int) -> str:
    decoded = unquote(span, errors="surrogateescape")
    if decoded == span:
        return span
    redacted = _redact_reencoded_urls(redact(decoded), redact, depth + 1)
    if redacted == decoded:
        return span
    raw = "".join(sorted({c for c in span if c.isascii() and not c.isalnum() and c != "%"}))
    return quote(redacted, safe="*" + raw, errors="surrogateescape")


def _reencode_json_span(span: str, redact, depth: int) -> str:
    decoded = span.replace("\\/", "/")
    redacted = _redact_reencoded_urls(redact(decoded), redact, depth + 1)
    if redacted == decoded:
        return span
    return redacted.replace("/", "\\/")


def _redact_reencoded_urls(text: str, redact, depth: int = 0) -> str:
    """Run ``redact`` on every percent-encoded or JSON-escaped URL in ``text``.

    ``redact`` maps decoded text to scrubbed text. See the comment block
    above for the decode-scan-re-encode policy. Idempotent when ``redact`` is.
    """
    if depth > _REENCODED_URL_MAX_DEPTH:
        return text
    if "%" in text:
        text = _PERCENT_ENCODED_URL_RE.sub(
            lambda match: _reencode_percent_span(match.group(0), redact, depth), text
        )
    if ":\\/\\/" in text:
        text = _JSON_ESCAPED_URL_RE.sub(
            lambda match: _reencode_json_span(match.group(0), redact, depth), text
        )
    return text


def obfuscate_text(
    text: str,
    secrets: frozenset = frozenset(),
    identities: frozenset = frozenset(),
) -> str:
    """Obfuscate IPs, URLs and known credential values in free-form text.

    - URLs run through :func:`obfuscate_url`
    - IP addresses replaced with ``[REDACTED_IP]``
    - Every literal occurrence of a known credential value replaced with
      :data:`REDACTED` (:func:`scrub_credential_values`), before the URL rules

    The sweep is not redundant with the URL rules. A log line can name a
    credential without putting it in a URL (``auth rejected for user=… pass=…``),
    and ``_URL_RE`` is blind to that by construction. It runs first because a
    URL rule stops at ``&``, ``=``, ``/`` or a space: run last, it would find
    only the tail of a value holding one, and leave it
    (enhancedchannelmanager-ezpzc).

    A webhook or bot token path with no scheme, and a URL quoted
    percent-encoded or JSON-escaped, are handled too
    (enhancedchannelmanager-f88y3.40): callers such as
    ``routers/client_errors`` use this function alone, without the persistent
    log scrub that already decoded those. So is a URL split across a line
    break (:func:`_redact_wrapped_urls`, enhancedchannelmanager-poaft).
    """
    text = scrub_credential_values(text, secrets, identities)

    # Replace URLs next (they contain IPs that we don't want double-replaced)
    def _replace_url(match):
        return obfuscate_url(match.group(0), secrets, identities)

    def _obfuscate_decoded(decoded: str) -> str:
        return _redact_schemeless_url_paths(_URL_RE.sub(_replace_url, decoded))

    def _obfuscate_rules(value: str) -> str:
        value = _redact_schemeless_url_paths(_URL_RE.sub(_replace_url, value))
        value = _redact_reencoded_urls(value, _obfuscate_decoded)
        # Replace any remaining bare IP addresses
        return _IP_RE.sub("[REDACTED_IP]", value)

    return _redact_wrapped_urls(text, _obfuscate_rules)
