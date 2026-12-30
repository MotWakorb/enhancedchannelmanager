#!/usr/bin/env python3
"""Repository-wide secret scan that blocks a pull request (bead enhancedchannelmanager-f4ohc).

Origin: the 9naez post-mortem. An 8-digit M3U provider password and a
provider's full Xtream Codes stream URL reached the public history as test
fixtures and CHANGELOG sample data (beads 9naez, 9w61z). GitHub's provider
patterns cannot recognise either: neither is a vendor token. This scan runs on
every pull request inside the required ``Backend Tests`` check.

Two layers, both over the tracked files (``git ls-files``):

``detect-secrets``
    The pinned detect-secrets 1.5.0 with its default plugins, configured by
    ``.secrets.baseline``. Every entry in the baseline was looked at and is
    marked ``is_secret: false``. A finding that is not in the baseline fails
    the scan, and so does a baseline entry that is not marked as a reviewed
    false positive. Findings match the baseline by file, type and hash, not
    by line, so moving code never fails the scan.

``ecm``
    Patterns detect-secrets lacks, specific to what ECM handles:

    * ``xtream-url``: credentials in a URL, as ``user:pass@host``, as an
      Xtream Codes ``/get.php`` (or ``player_api.php``, ``xmltv.php``,
      ``panel_api.php``) query with a ``password=`` parameter, or as a
      ``/live/``, ``/movie/``, ``/series/`` (or bare ``host:port``) path
      carrying a user and password segment. A host reserved for
      documentation or testing (see ``is_reserved_host``) does not fire.
    * ``numeric-password``: a password-keyed value of six or more digits,
      whatever the host. That is the shape of the leaked M3U password. An
      obviously fake run (``123456``, ``00000000``, ``12121212``) does not
      fire.
    * ``webhook-token``: Discord webhook URLs and bot tokens, Telegram bot
      tokens, Slack webhook URLs and ``xox`` tokens. A value marked as fake
      by a word inside it (``fake``, ``test``, ``example`` ...) does not
      fire.

    Intentional fixtures that fire anyway go in ``ECM_ALLOWLIST`` with a
    path, a rule and a reason.

Output names the rule or type and ``path:line`` only, never the matched
value: the CI log of a public repository is public, and a hash of a short
secret is as good as the secret.

Usage::

    python3 scripts/secret_scan.py                 # both layers, repo root
    python3 scripts/secret_scan.py --layer ecm     # stdlib only
    python3 scripts/secret_scan.py --root DIR      # scan another tree

``docs/security/secret-scanning.md`` covers updating the baseline and the
allowlist.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_NAME = ".secrets.baseline"

# Used only where git is unavailable (an exported tree such as `git archive`,
# or an image copy without `.git`). None of these is tracked source.
UNTRACKED_DIRECTORIES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "coverage",
        "playwright-report",
        "test-results",
    }
)


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    rule: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.path}:{self.line}"


# ─── Tracked files ─────────────────────────────────────────────────────────


def tracked_files(root: Path) -> list[str]:
    """Return the tracked paths under ``root``, relative and POSIX-style.

    Falls back to walking the tree when ``root`` is not a git checkout.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = None
    if (root / ".git").exists():
        try:
            result = subprocess.run(
                ["git", "ls-files", "-z"], cwd=root, env=env, capture_output=True, check=False
            )
        except OSError:
            result = None
    if result is not None and result.returncode == 0:
        return sorted(name for name in os.fsdecode(result.stdout).split("\0") if name)
    names = []
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if d not in UNTRACKED_DIRECTORIES)
        for filename in filenames:
            names.append((Path(directory) / filename).relative_to(root).as_posix())
    return sorted(names)


def _read_text(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


# ─── ECM layer: reserved hosts and obviously fake values ──────────────────

# Domains reserved for documentation and testing (RFC 2606, RFC 6761), plus
# the `.local` and `.internal` names that never resolve on the public
# internet. A subdomain of any of them is reserved too.
RESERVED_SUFFIXES = (
    "example",
    "example.com",
    "example.net",
    "example.org",
    "invalid",
    "test",
    "localhost",
    "local",
    "internal",
)

# Documentation and loopback networks: RFC 5737, RFC 3849, loopback.
RESERVED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "127.0.0.0/8",
        "0.0.0.0/8",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "::1/128",
        "2001:db8::/32",
    )
)

# Characters that mark a templated or elided placeholder rather than a value.
PLACEHOLDER_CHARS = re.compile(r"[{}$<>*%\[\]\\]|\.\.\.")


def is_reserved_host(host: str) -> bool:
    """True for a host that cannot name a real provider.

    That is a documentation or test domain, a documentation or loopback
    address, a single-label name (``localhost``, ``dispatcharr``, ``host``:
    a container or placeholder name, never a public provider) or a templated
    placeholder.
    """
    host = host.strip().strip("[]").rstrip(".").lower()
    if not host or PLACEHOLDER_CHARS.search(host):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return any(address in network for network in RESERVED_NETWORKS)
    if "." not in host:
        return True
    return any(host == suffix or host.endswith("." + suffix) for suffix in RESERVED_SUFFIXES)


FAKE_WORDS = re.compile(
    r"fake|test|example|dummy|sample|synthetic|placeholder|redact|unregistered|"
    r"invalid|sentinel|not[-_]?a[-_]?real|xxxx",
    re.IGNORECASE,
)


def is_fake_digits(value: str) -> bool:
    """True for a digit run nobody would use as a real password."""
    if len(set(value)) <= 2:
        return True
    ascending = "01234567890123456789"
    descending = ascending[::-1]
    return value in ascending or value in descending


# ─── ECM layer: patterns ──────────────────────────────────────────────────

_HOST = r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
_PORT = r"(?::(?P<port>\d{1,5}))?"
_SEGMENT = r"[^/\s\"'`<>?#]+"

URL_USERINFO = re.compile(
    r"\b[a-z][a-z0-9+.-]{1,15}://"
    r"(?P<user>[^\s/@:\"'`<>]+):(?P<password>[^\s/@\"'`<>]+)@" + _HOST + _PORT,
    re.IGNORECASE,
)
XTREAM_QUERY = re.compile(
    r"\b(?:https?://)?" + _HOST + _PORT +
    r"/(?:get|player_api|xmltv|panel_api)\.php\?[^\s\"'`<>]*?"
    r"\bpassword=(?P<password>[^&\s\"'`<>#]+)",
    re.IGNORECASE,
)
QUERY_USERNAME = re.compile(r"[?&]username=([^&\s\"'`<>#]+)", re.IGNORECASE)
XTREAM_PATH = re.compile(
    r"\bhttps?://" + _HOST + _PORT +
    r"/(?:live|movie|series|timeshift)/(?P<user>" + _SEGMENT + r")/(?P<password>" + _SEGMENT + r")/",
    re.IGNORECASE,
)
# The short Xtream form, `host:port/<user>/<password>/<stream id>`, ending the
# URL. An explicit port, a numeric last segment with nothing after it, and a
# first segment that is not `api` keep ordinary REST paths out.
XTREAM_SHORT_PATH = re.compile(
    r"\bhttps?://" + _HOST + r":(?P<port>\d{2,5})"
    r"/(?!api/)(?P<user>" + _SEGMENT + r")/(?P<password>" + _SEGMENT + r")/\d+(?:\.(?:ts|m3u8|mp4|mkv))?"
    r"(?![/\w.])",
    re.IGNORECASE,
)

# A credential pair made only of these words is a placeholder, not a value:
# `https://user:pw@graph.microsoft.com/...` in an outbound-policy test. Both
# halves must be on the list, so any made-up but plausible value still fires.
PLACEHOLDER_USERS = frozenset({"user", "username", "u", "a", "x"})
PLACEHOLDER_PASSWORDS = frozenset({"pass", "password", "pw", "p", "secret", "b", "x", "y"})

PASSWORD_NUMERIC = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*(?:password|passwd|pwd|pass)(?![A-Za-z0-9])"
    r"[\"']?\s*(?:=>|[:=])\s*[\"']?(?P<value>\d{6,})(?!\w)",
    re.IGNORECASE,
)

WEBHOOK_PATTERNS = (
    re.compile(
        r"https?://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/"
        r"(?P<id>\d{15,22})/(?P<token>[A-Za-z0-9_-]{30,})"
    ),
    re.compile(r"(?<![A-Za-z0-9_-])(?P<token>[MNO][A-Za-z0-9_-]{23,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,40})(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9])(?P<id>\d{8,10}):(?P<token>AA[A-Za-z0-9_-]{30,40})(?![A-Za-z0-9_-])"),
    re.compile(
        r"https://hooks\.slack\.com/(?:services|workflows|triggers)/"
        r"(?P<token>T[A-Za-z0-9_]+/[A-Za-z0-9_]+/[A-Za-z0-9_]{8,})"
    ),
    re.compile(r"(?<![A-Za-z0-9])(?P<token>xox[abposr]-[A-Za-z0-9-]{10,})"),
)

# Telegram's own documentation example (core.telegram.org/bots/api), used
# verbatim by redaction tests as the canonical bot-token shape.
DOCUMENTED_EXAMPLE_TOKENS = frozenset({"123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"})

# Intentional fixtures that fire anyway: (path, rule) -> (count, reason). The
# entry covers at most `count` findings of that rule in that file, so a new
# match in an allowlisted file still fails. Keep this small; prefer moving a
# fixture to a reserved host or an obviously fake value.
ECM_ALLOWLIST: dict[tuple[str, str], tuple[int, str]] = {
    ("backend/tests/services/test_attribution_reconciler.py", "xtream-url"): (
        4,
        "made-up Xtream URLs (example-user) on a provider.tv host; the reconciler "
        "under test parses the Xtream path and query shapes",
    ),
    ("backend/tests/routers/test_stats_attribution.py", "xtream-url"): (
        1,
        "made-up Xtream stream URL (motuser/motpass) on a provider.tv host, the "
        "attribution fixture for an Xtream path",
    ),
    ("backend/tests/unit/test_ezpzc_debug_bundle_value_sweep_order.py", "xtream-url"): (
        1,
        "made-up userinfo (ezpzcuser) on a private address; the test plants it to "
        "prove the debug-bundle sweep redacts it",
    ),
    ("backend/tests/security/test_f88y3_15_router_log_redaction.py", "webhook-token"): (
        1,
        "made-up Telegram bot token (S15_TG_TOKEN) planted to prove router logs "
        "redact it",
    ),
}


def _credential_url_findings(text: str) -> list[tuple[int, str]]:
    hits = []
    for pattern in (URL_USERINFO, XTREAM_QUERY, XTREAM_PATH, XTREAM_SHORT_PATH):
        for match in pattern.finditer(text):
            if is_reserved_host(match.group("host")):
                continue
            password = match.group("password")
            if PLACEHOLDER_CHARS.search(password):
                continue
            user = match.groupdict().get("user")
            if user is None:
                query_user = QUERY_USERNAME.search(match.group(0))
                user = query_user.group(1) if query_user else None
            if user is not None and PLACEHOLDER_CHARS.search(user):
                continue
            if user is not None and (
                user.lower() in PLACEHOLDER_USERS and password.lower() in PLACEHOLDER_PASSWORDS
            ):
                continue
            hits.append((match.start(), "xtream-url"))
    return hits


def _numeric_password_findings(text: str) -> list[tuple[int, str]]:
    return [
        (match.start(), "numeric-password")
        for match in PASSWORD_NUMERIC.finditer(text)
        if not is_fake_digits(match.group("value"))
    ]


def _webhook_findings(text: str) -> list[tuple[int, str]]:
    hits = []
    for pattern in WEBHOOK_PATTERNS:
        for match in pattern.finditer(text):
            if match.group(0) in DOCUMENTED_EXAMPLE_TOKENS:
                continue
            if FAKE_WORDS.search(match.group("token")):
                continue
            hits.append((match.start(), "webhook-token"))
    return hits


def scan_text(path: str, text: str) -> list[Finding]:
    """Return the ECM findings in one file's text, one per rule and line."""
    offsets = (
        _credential_url_findings(text) + _numeric_password_findings(text) + _webhook_findings(text)
    )
    if not offsets:
        return []
    starts = [0] + [index + 1 for index, char in enumerate(text) if char == "\n"]
    findings = {Finding(path, _line_number(starts, offset), rule) for offset, rule in offsets}
    kept = []
    for rule in sorted({finding.rule for finding in findings}):
        of_rule = sorted(finding for finding in findings if finding.rule == rule)
        allowed = ECM_ALLOWLIST.get((path, rule))
        if allowed is not None and len(of_rule) <= allowed[0]:
            continue
        kept.extend(of_rule)
    return sorted(kept)


def _line_number(starts: list[int], offset: int) -> int:
    low, high = 0, len(starts)
    while low + 1 < high:
        middle = (low + high) // 2
        if starts[middle] <= offset:
            low = middle
        else:
            high = middle
    return low + 1


def scan_ecm(root: Path, paths: list[str] | None = None) -> list[Finding]:
    """Run the ECM rules over ``paths`` (default: every tracked file)."""
    findings: list[Finding] = []
    for name in paths if paths is not None else tracked_files(root):
        if name == BASELINE_NAME:
            continue
        text = _read_text(root / name)
        if text is None:
            continue
        findings.extend(scan_text(name, text))
    return sorted(findings)


# ─── detect-secrets layer ─────────────────────────────────────────────────


def scan_detect_secrets(
    root: Path, baseline_path: Path | None = None, processes: int | None = None
) -> tuple[list[Finding], list[Finding]]:
    """Scan the tracked files with detect-secrets under the baseline's settings.

    Returns ``(new, unreviewed)``: findings missing from the baseline, and
    baseline entries not marked ``is_secret: false``.
    """
    from detect_secrets.core import baseline as ds_baseline
    from detect_secrets.core.secrets_collection import SecretsCollection
    from detect_secrets.settings import get_settings

    baseline_path = baseline_path or root / BASELINE_NAME
    raw = ds_baseline.load_from_file(str(baseline_path))
    known = ds_baseline.load(raw, filename=str(baseline_path))

    unreviewed = sorted(
        Finding(name, entry.get("line_number", 0), entry["type"])
        for name, entries in raw.get("results", {}).items()
        for entry in entries
        if entry.get("is_secret") is not False
    )

    exclude_files = [
        re.compile(pattern)
        for pattern in get_settings()
        .filters.get("detect_secrets.filters.regex.should_exclude_file", {})
        .get("pattern", [])
    ]
    names = [
        name
        for name in tracked_files(root)
        if name != BASELINE_NAME
        and not any(pattern.search(name) for pattern in exclude_files)
        and (root / name).is_file()
        and not (root / name).is_symlink()
    ]

    previous = os.getcwd()
    os.chdir(root)
    try:
        scanned = SecretsCollection()
        if processes == 1:
            for name in names:
                scanned.scan_file(name)
        else:
            scanned.scan_files(*names, num_processors=processes or os.cpu_count() or 1)
    finally:
        os.chdir(previous)

    new = sorted(
        {Finding(name, secret.line_number, secret.type) for name, secret in scanned - known}
    )
    return new, unreviewed


# ─── Command line ─────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--layer", choices=("all", "detect-secrets", "ecm"), default="all")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    failed = False
    if args.layer in ("all", "ecm"):
        findings = scan_ecm(root)
        print(f"ECM credential patterns: {len(findings)} finding(s)")
        for finding in findings:
            print(f"  {finding}")
        failed |= bool(findings)

    if args.layer in ("all", "detect-secrets"):
        new, unreviewed = scan_detect_secrets(root, args.baseline)
        print(f"detect-secrets: {len(new)} finding(s) not in {BASELINE_NAME}")
        for finding in new:
            print(f"  {finding}")
        if unreviewed:
            print(f"detect-secrets: {len(unreviewed)} baseline entr(ies) not marked is_secret: false")
            for finding in unreviewed:
                print(f"  {finding}")
        failed |= bool(new) or bool(unreviewed)

    if failed:
        print(
            "\nSecret scan failed. Values are never printed. Remove the value, or, if it is "
            "a reviewed false positive, follow docs/security/secret-scanning.md.",
            file=sys.stderr,
        )
        return 1
    print("Secret scan passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
