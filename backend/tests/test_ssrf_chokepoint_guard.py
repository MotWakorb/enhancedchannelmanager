"""CI guard — forbid raw outbound calls in cloud_storage adapters.

Bead enhancedchannelmanager-0i2vt.5 / threat model §9.4 item 1 + §9.2 row B4:
the SSRF validator is only effective if it is the SINGLE chokepoint. An adapter
that opens its own HTTP connection (httpx / requests / urllib / aiohttp) or
constructs a boto3 client straight from an operator-supplied endpoint URL
bypasses the validator entirely — "SSRF protection is theatre."

This test is the build-failing guard. It does a lightweight AST scan of every
module under ``backend/cloud_storage/`` and FAILS if it finds a raw outbound
primitive that is not annotated as routed through the chokepoint.

How the guard is enforced
-------------------------
* It runs in the normal backend pytest suite (``.github/workflows/test.yml``
  → "Run pytest"), so any PR that re-introduces a raw outbound call in an
  adapter turns this test red and blocks the merge gate.
* An adapter that legitimately needs to make a call MUST route it through
  ``security.ssrf`` (the validated client / ``validate_outbound_url``). The
  scan ignores any module that imports ``security.ssrf`` AND tags the call
  site with a ``# ssrf-ok:`` comment giving the reason — see ``_ALLOW_TAG``.
  This keeps the guard honest: the escape hatch is explicit and greppable, not
  a silent default.

What this guard is, and is not (bead nhwb1, review N1): an accident lint. It
catches the ordinary ways a raw client slips into a scanned module (an import,
a client built without the pinned transport, a module-level httpx call). It
is not a bypass-proof control: code written to evade it (``getattr`` on an
imported name, ``importlib``, a helper in an unscanned module) can. The
security property is the per-request check in
``security.stream_outbound.SSRFPinnedTransport`` and the behaviour tests that
drive each client through it; this guard keeps new code on that path.

Why AST, not grep: a substring grep trips on strings, comments, and the word
"requests" in prose. The AST scan keys on actual ``import`` statements and
call expressions, so it has far fewer false positives while still being a hard
gate. A plain-text fallback covers ``# ssrf-ok:`` tagging.

NOTE: As of .5 the adapters are NOT yet migrated onto the chokepoint (that is
bead .8). Today's adapters DO contain raw calls. So this guard is written to
ASSERT THE CURRENT INVENTORY and FAIL if NEW untagged raw outbound primitives
appear beyond the known-baseline set. When .8 migrates an adapter, it removes
the baseline entry; when the baseline is empty the guard becomes a pure
"no raw outbound" gate. This makes the guard useful immediately (catches a new
bypass in a new adapter) without falsely failing on the pre-.8 baseline.
"""
import ast
from pathlib import Path

import httpx
import pytest

# Outbound HTTP primitives that must not be used raw in an adapter. Includes the
# generic HTTP clients AND the provider SDKs that do their own DNS + connect
# (boto3, dropbox, google api client) — those are exactly the §9.2 row B4 / §9.5
# "SDK bypasses the validator" concern, so they count as raw outbound for the
# chokepoint guard. urllib.parse (pure URL parsing, no I/O) is explicitly
# exempted in the scanner.
_FORBIDDEN_IMPORT_ROOTS = {
    "httpx", "requests", "urllib", "aiohttp", "http", "boto3",
    "dropbox", "google", "googleapiclient", "websockets",
}
_ALLOW_TAG = "ssrf-ok:"

CLOUD_DIR = Path(__file__).resolve().parent.parent / "cloud_storage"

# Sync module home (bead enhancedchannelmanager-1t3al / threat model §11
# Addendum D row D1). The cross-instance remote-client factory makes the SAME
# class of operator-configurable outbound request the cloud adapters make, so it
# is subject to the SAME SSRF chokepoint. Without this extension the guard would
# scan ONLY cloud_storage/ and SSRF enforcement would be theatre for the new
# outbound path: a raw httpx/requests call in the sync module would slip through.
# The sync factory (tasks/dbas_sync_client.py) imports no HTTP library: its
# remote client is a DispatcharrClient on the shared SSRFPinnedTransport (bead
# xgp4y). A NEW untagged raw outbound call in any tasks/dbas_sync*.py turns the
# guard red.
SYNC_DIR = Path(__file__).resolve().parent.parent / "tasks"
# Only the sync-client modules in tasks/ are in scope (the rest of tasks/ is the
# local scheduler surface, not operator-configurable outbound destinations).
_SYNC_GLOB = "dbas_sync*.py"

# Media-server clients (bead enhancedchannelmanager-cl8z5). The Emby, Plex and
# Jellyfin clients reach an operator-configured base URL, so they are the same
# class of outbound request. Each imports httpx only to build a client on
# security.stream_outbound.SSRFPinnedTransport and tags that import.
BACKEND_DIR = Path(__file__).resolve().parent.parent
_MEDIA_CLIENTS = ("emby_client.py", "plex_client.py", "jellyfin_client.py")

# Dispatcharr clients (bead enhancedchannelmanager-8mpbh). The REST client, the
# login provider and the channel_stats WebSocket all reach the operator's
# Dispatcharr URL with a credential. The two httpx clients pin through
# SSRFPinnedTransport; the WebSocket connects to the address security.ssrf
# checked. Each tags its import.
_DISPATCHARR_CLIENTS = (
    "dispatcharr_client.py",
    "auth/providers/dispatcharr.py",
    "channel_stats_subscriber.py",
)

# ECM's own reads of provider URLs (bead nhwb1): the M3U playlist for stream
# metadata, and XMLTV sources for the LCN lookups and the guide migration. The
# URLs come from M3U accounts and EPG sources (an Xtream Codes playlist URL
# carries the account's credentials). Both routers fetch only through
# security.stream_outbound.stream_request and import httpx for its timeout and
# exception types.
_PROVIDER_FETCH_MODULES = ("routers/m3u.py", "routers/epg.py")

# In the media and Dispatcharr clients and the provider-fetch routers a tagged
# import is not enough on its own: what the module does with httpx and
# websockets is checked too (``_unpinned_outbound``). Every httpx client must
# be built with ``transport=SSRFPinnedTransport(...)``, every
# ``stream_request`` call may pass only that as its transport, and every
# WebSocket connect must pass ``host=`` (the checked address); anything else
# would resolve the name and connect by itself.
#
# The OneDrive adapter (bead 73dgw) reaches two fixed Microsoft hosts with an
# httpx client; it is held to the same rule. So are the Google Drive adapter
# (bead 9buo8), which reaches two fixed Google hosts and imports no Google SDK,
# and the Dropbox adapter (bead nponj), which reaches three fixed Dropbox hosts.
_PINNED_CLOUD_ADAPTERS = (
    "cloud_storage/onedrive_adapter.py",
    "cloud_storage/gdrive_adapter.py",
    "cloud_storage/dropbox_adapter.py",
)
_PINNED_CLIENT_MODULES = (
    _MEDIA_CLIENTS + _DISPATCHARR_CLIENTS + _PROVIDER_FETCH_MODULES + _PINNED_CLOUD_ADAPTERS
)

# Known pre-.8 baseline: modules that still make raw outbound calls today and
# are scheduled to be migrated onto the chokepoint in bead .8. The guard
# tolerates these specific modules so it does not falsely fail before .8, but
# FAILS LOUDLY if a brand-new adapter shows up with a raw outbound primitive.
# bead .8 MUST shrink this set as it migrates each adapter.
# bead .8 migrated s3/gdrive/webdav onto the chokepoint (boto3/google imports
# now carry the `# ssrf-ok:` tag because the endpoint is pre-validated via
# security.ssrf before the SDK call). onedrive/dropbox were DEFERRED to a
# v0.18.x follow-up (policy decision of 2026-06-17 — drop them from v0.18.0), so they
# keep their raw outbound calls and remain on the baseline. Bead 73dgw moved
# onedrive onto SSRFPinnedTransport and off the baseline. Bead 9buo8 replaced
# the Google SDK in gdrive with httpx on SSRFPinnedTransport. Bead nponj
# replaced the Dropbox SDK with httpx on SSRFPinnedTransport and took dropbox
# off the baseline too, so the baseline is empty and the guard is a pure "no
# raw outbound" gate for cloud_storage/.
_PRE_8_BASELINE: set[str] = set()


def _adapter_modules():
    cloud = [p for p in CLOUD_DIR.glob("*.py") if p.name != "__init__.py"]
    sync = list(SYNC_DIR.glob(_SYNC_GLOB))
    media = [BACKEND_DIR / name for name in _MEDIA_CLIENTS]
    dispatcharr = [BACKEND_DIR / name for name in _DISPATCHARR_CLIENTS]
    provider_fetch = [BACKEND_DIR / name for name in _PROVIDER_FETCH_MODULES]
    assert cloud, f"no cloud adapter cases discovered in {CLOUD_DIR}"
    assert sync, f"no sync adapter cases discovered in {SYNC_DIR}"
    assert all(p.is_file() for p in media), f"media clients missing: {media}"
    assert all(p.is_file() for p in dispatcharr), f"Dispatcharr clients missing: {dispatcharr}"
    assert all(p.is_file() for p in provider_fetch), f"provider-fetch routers missing: {provider_fetch}"
    return sorted(set(cloud + sync + media + dispatcharr + provider_fetch))


# What a pinned-client module may use from httpx (bead 8mpbh, review S2):
# value and exception types, which open no connection. ``AsyncClient`` /
# ``Client`` only as a call with ``transport=SSRFPinnedTransport(...)``, and
# ``AsyncHTTPTransport`` (the socket layer) only inside ``_socket_transport``,
# the factory the pinned transport is given. Anything else (``httpx.get``,
# ``httpx.stream``, ``MockTransport``, a client class passed around as a value)
# is a finding. Type annotations are not executed calls and are skipped.
_HTTPX_VALUE_TYPES = {"Timeout", "Limits", "Request", "Response", "URL"}
_HTTPX_EXCEPTIONS = {
    name for name in dir(httpx)
    if isinstance(getattr(httpx, name), type) and issubclass(getattr(httpx, name), BaseException)
}
_HTTPX_CLIENTS = {"AsyncClient", "Client"}
_SOCKET_TRANSPORT = "AsyncHTTPTransport"
_SOCKET_TRANSPORT_HOME = "_socket_transport"
# The attribute the WebSocket subscriber keeps its connect callable in.
_WS_CONNECT_ATTR = "_connect_factory"


def _keyword(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_pinned_transport(node) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "SSRFPinnedTransport"
    )


def _unpinned_outbound(source: str):
    """Return (lineno, description) for outbound primitives a pinned-client module may not use.

    Aliases are resolved: ``import httpx as hx``, ``import httpx._client``,
    ``from httpx import AsyncClient as C`` and ``from websockets.asyncio.client
    import connect as c`` are all tracked to what they name. Every call of a
    WebSocket ``connect`` name, and of ``<obj>._connect_factory``, must pass
    ``host=`` (the checked address); a ``connect`` name may otherwise only be
    stored in ``_connect_factory``.
    """
    tree = ast.parse(source)
    findings = []
    httpx_modules: set[str] = set()
    httpx_members: dict[str, str] = {}
    ws_modules: set[str] = set()
    ws_connects: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                bound = alias.asname or root
                if root == "httpx":
                    httpx_modules.add(bound)
                elif root == "websockets":
                    ws_modules.add(bound)
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            for alias in node.names:
                bound = alias.asname or alias.name
                if root == "httpx":
                    if alias.name == "*":
                        findings.append((node.lineno, "from httpx import *"))
                    httpx_members[bound] = alias.name
                elif root == "websockets":
                    if alias.name == "*":
                        findings.append((node.lineno, "from websockets... import *"))
                    if alias.name == "connect":
                        ws_connects.add(bound)

    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    annotation_nodes: set[int] = set()
    for node in ast.walk(tree):
        roots = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None and arg.annotation is not None:
                    roots.append(arg.annotation)
            if node.returns is not None:
                roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        for root_node in roots:
            annotation_nodes.update(id(n) for n in ast.walk(root_node))

    def enclosing_function(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
        return None

    def called(node):
        parent = parents.get(node)
        return parent if isinstance(parent, ast.Call) and parent.func is node else None

    def stored_as_connect_factory(node):
        while node in parents:
            parent = parents[node]
            if isinstance(parent, ast.Assign):
                return any(
                    isinstance(t, ast.Attribute) and t.attr == _WS_CONNECT_ATTR
                    for t in parent.targets
                )
            if not isinstance(parent, (ast.BoolOp, ast.IfExp)):
                return False
            node = parent
        return False

    for node in ast.walk(tree):
        if id(node) in annotation_nodes:
            continue
        member = None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in httpx_modules:
            member = node.attr
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in httpx_members:
                member = httpx_members[node.id]
            elif node.id in httpx_modules and not (
                isinstance(parents.get(node), ast.Attribute) and parents[node].value is node
            ):
                findings.append((node.lineno, f"the httpx module used as a value ({node.id})"))
                continue
        if member is not None:
            if member in _HTTPX_VALUE_TYPES or member in _HTTPX_EXCEPTIONS:
                continue
            call = called(node)
            if member in _HTTPX_CLIENTS:
                if call is None or not _is_pinned_transport(_keyword(call, "transport")):
                    findings.append((node.lineno, f"httpx.{member} without SSRFPinnedTransport"))
                continue
            if member == _SOCKET_TRANSPORT and enclosing_function(node) == _SOCKET_TRANSPORT_HOME:
                continue
            findings.append((node.lineno, f"httpx.{member}"))
            continue

        # stream_request builds its own pinned client; a transport handed to
        # it replaces that one, so only SSRFPinnedTransport(...) may be.
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == "stream_request")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "stream_request")
        ):
            transport = _keyword(node, "transport")
            if transport is not None and not _is_pinned_transport(transport):
                findings.append((node.lineno, "stream_request with an unpinned transport"))
            continue

        # WebSocket connects.
        is_connect = (
            isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in ws_connects
        ) or (
            isinstance(node, ast.Attribute) and node.attr == "connect"
            and isinstance(node.value, (ast.Name, ast.Attribute))
            and ast.unparse(node.value).split(".")[0] in ws_modules
        )
        is_factory = isinstance(node, ast.Attribute) and node.attr == _WS_CONNECT_ATTR \
            and isinstance(node.ctx, ast.Load)
        if is_connect or is_factory:
            call = called(node)
            if call is not None:
                if _keyword(call, "host") is None:
                    findings.append((node.lineno, "WebSocket connect without host="))
            elif is_connect and not stored_as_connect_factory(node):
                findings.append((node.lineno, "WebSocket connect used as a value"))
    return findings


def _has_allow_tag(source: str, lineno: int) -> bool:
    """Return True if the source line (1-based) carries the # ssrf-ok: tag."""
    lines = source.splitlines()
    if 1 <= lineno <= len(lines):
        return _ALLOW_TAG in lines[lineno - 1]
    return False


def _forbidden_outbound_nodes(source: str):
    """Yield (lineno, description) for raw outbound primitives in ``source``.

    Detects:
      * ``import httpx`` / ``import requests`` / etc.
      * ``from urllib import request`` / ``from httpx import ...`` etc.
      * attribute calls like ``boto3.client(...)``, ``httpx.AsyncClient(...)``,
        ``requests.get(...)`` where the root name is a forbidden import.
    Skips any node whose line carries the ``# ssrf-ok:`` tag.
    """
    tree = ast.parse(source)
    findings = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                # urllib.parse is pure URL parsing (no I/O) — allow it.
                if alias.name.startswith("urllib.parse"):
                    continue
                if root in _FORBIDDEN_IMPORT_ROOTS:
                    if not _has_allow_tag(source, node.lineno):
                        findings.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            if mod.startswith("urllib.parse"):
                continue
            if root in _FORBIDDEN_IMPORT_ROOTS:
                if not _has_allow_tag(source, node.lineno):
                    findings.append((node.lineno, f"from {mod} import ..."))

    return findings


class TestCloudStorageChokepointGuard:
    def test_cloud_dir_exists(self):
        assert CLOUD_DIR.is_dir(), f"cloud_storage dir not found at {CLOUD_DIR}"

    @pytest.mark.parametrize("module_path", _adapter_modules(), ids=lambda p: p.name)
    def test_no_new_raw_outbound_calls(self, module_path):
        """A module with raw outbound primitives must be a known .8 baseline.

        New modules (not in the pre-.8 baseline) must contain ZERO raw outbound
        primitives — they have to route through ``security.ssrf``.
        """
        source = module_path.read_text()
        findings = _forbidden_outbound_nodes(source)

        if not findings:
            return  # clean — nothing to check

        if module_path.name in _PRE_8_BASELINE:
            pytest.skip(
                f"{module_path.name} is a known pre-.8 raw-outbound baseline "
                f"(migrate onto security.ssrf in bead .8): {findings}"
            )

        detail = ", ".join(f"L{ln}: {desc}" for ln, desc in findings)
        pytest.fail(
            f"{module_path.name} makes a RAW outbound call that bypasses the "
            f"SSRF chokepoint ({detail}). Route it through security.ssrf "
            f"(validate_outbound_url / the validated client). If this is "
            f"genuinely the validated path, tag the line with '# {_ALLOW_TAG} "
            f"<reason>'. See docs/security/threat_model_dbas_import.md §9.4 "
            f"item 1 / row B4."
        )

    def test_sync_module_is_in_scope(self):
        """The guard MUST cover the sync module dir (bead 1t3al / D1).

        Regression guard for the extension itself: if the sync-client module
        stops being scanned (glob typo, file move), SSRF enforcement silently
        reverts to theatre for the new outbound path. Assert the real factory
        module is among the scanned set.
        """
        scanned = {p.name for p in _adapter_modules()}
        assert "dbas_sync_client.py" in scanned, (
            "sync remote-client factory is NOT scanned by the SSRF chokepoint "
            "guard — the D1 guard-extension AC is unenforced"
        )

    def test_media_clients_are_in_scope(self):
        """The Emby, Plex and Jellyfin clients are scanned (bead cl8z5)."""
        scanned = {p.name for p in _adapter_modules()}
        assert set(_MEDIA_CLIENTS) <= scanned

    def test_onedrive_is_scanned_and_off_the_baseline(self):
        """Bead 73dgw: no exemption, and its httpx use is checked too."""
        scanned = set(_adapter_modules())
        assert CLOUD_DIR / "onedrive_adapter.py" in scanned
        assert "onedrive_adapter.py" not in _PRE_8_BASELINE
        assert set(_PINNED_CLOUD_ADAPTERS) <= set(_PINNED_CLIENT_MODULES)

    def test_onedrive_fails_once_its_transport_is_dropped(self):
        source = (CLOUD_DIR / "onedrive_adapter.py").read_text()
        assert "transport=SSRFPinnedTransport(" in source
        unpinned = source.replace("transport=SSRFPinnedTransport(", "_unpinned=SSRFPinnedTransport(")
        assert _unpinned_outbound(unpinned)
        assert _forbidden_outbound_nodes(source.replace("# ssrf-ok:", "# (tag removed):"))

    def test_gdrive_is_scanned_pinned_and_off_the_baseline(self):
        """Bead 9buo8: no exemption, and its httpx use is checked too."""
        scanned = set(_adapter_modules())
        assert CLOUD_DIR / "gdrive_adapter.py" in scanned
        assert "gdrive_adapter.py" not in _PRE_8_BASELINE
        assert "cloud_storage/gdrive_adapter.py" in _PINNED_CLIENT_MODULES

    def test_gdrive_fails_once_its_transport_is_dropped(self):
        source = (CLOUD_DIR / "gdrive_adapter.py").read_text()
        assert "transport=SSRFPinnedTransport(" in source
        unpinned = source.replace("transport=SSRFPinnedTransport(", "_unpinned=SSRFPinnedTransport(")
        assert _unpinned_outbound(unpinned)
        assert _forbidden_outbound_nodes(source.replace("# ssrf-ok:", "# (tag removed):"))

    def test_gdrive_has_one_tagged_import_and_no_google_sdk(self):
        """The only allow-tag is the pinned httpx import; no SDK import can hide behind one."""
        source = (CLOUD_DIR / "gdrive_adapter.py").read_text()
        tagged = [line for line in source.splitlines() if _ALLOW_TAG in line]
        assert len(tagged) == 1 and tagged[0].startswith("import httpx")
        tree = ast.parse(source)
        roots = {
            alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0] for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert not roots & {"google", "googleapiclient"}

    @pytest.mark.docs_content
    def test_the_gdrive_hosts_are_documented(self):
        """Bead 9buo8: the doc lists the adapter's two hosts and why."""
        doc = (BACKEND_DIR.parent / "docs" / "security" / "stream_outbound_ssrf.md").read_text()
        assert "### The Google Drive adapter" in doc
        assert "`oauth2.googleapis.com`" in doc
        assert "`www.googleapis.com`" in doc

    # Bead 0mr9t: the one host OneDrive reaches outside its two fixed hosts is
    # an upload session's uploadUrl. The exception is pinned to one pattern,
    # Microsoft 365 endpoint set 31 (*.sharepoint.com) narrowed to one label,
    # and documented in docs/security/stream_outbound_ssrf.md.
    def test_onedrive_upload_hosts_are_one_label_under_sharepoint_com(self):
        from cloud_storage import onedrive_adapter

        assert onedrive_adapter._UPLOAD_HOST_RE.pattern == (
            r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sharepoint\.com\Z"
        )
        accepted = onedrive_adapter._checked_upload_url(
            "https://contoso-my.sharepoint.com/personal/x/_api/v2.0/uploadSession?tempauth=t"
        )
        assert accepted.startswith("https://contoso-my.sharepoint.com/")

    @pytest.mark.parametrize("url", [
        "https://evil.example/up",
        "https://contoso.sharepoint.com.evil.example/up",
        "https://a.b.sharepoint.com/up",
        "https://sharepoint.com/up",
        "https://sn3302.up.1drv.com/up",
        "https://graph.microsoft.com/v1.0/up",
        "https://169.254.169.254/up",
        "http://contoso.sharepoint.com/up",
        "https://contoso.sharepoint.com:8443/up",
        "https://u:p@contoso.sharepoint.com/up",
    ])
    def test_an_upload_host_outside_the_allowlist_is_refused(self, url):
        from cloud_storage import onedrive_adapter
        from security.ssrf import SSRFError

        with pytest.raises(SSRFError):
            onedrive_adapter._checked_upload_url(url)

    @pytest.mark.docs_content
    def test_the_onedrive_upload_host_exception_is_documented(self):
        doc = (BACKEND_DIR.parent / "docs" / "security" / "stream_outbound_ssrf.md").read_text()
        assert "### The OneDrive upload-session exception" in doc
        assert "*.sharepoint.com" in doc

    def test_dropbox_is_scanned_pinned_and_off_the_baseline(self):
        """Bead nponj: a supported Dropbox goes through the guard, no exemption."""
        from cloud_storage import SUPPORTED_PROVIDERS

        scanned = set(_adapter_modules())
        assert CLOUD_DIR / "dropbox_adapter.py" in scanned
        assert "dropbox_adapter.py" not in _PRE_8_BASELINE
        assert "cloud_storage/dropbox_adapter.py" in _PINNED_CLOUD_ADAPTERS
        assert "dropbox" in SUPPORTED_PROVIDERS

    def test_the_three_httpx_adapters_are_pinned_with_no_exemption(self):
        """OneDrive, Google Drive and Dropbox all fall under the pinned-client
        rule, and no cloud adapter is exempt (beads 73dgw, 9buo8, nponj)."""
        assert _PRE_8_BASELINE == set()
        assert {
            "cloud_storage/onedrive_adapter.py",
            "cloud_storage/gdrive_adapter.py",
            "cloud_storage/dropbox_adapter.py",
        } <= set(_PINNED_CLIENT_MODULES)

    @pytest.mark.docs_content
    def test_the_doc_no_longer_describes_a_dropbox_exemption(self):
        doc = (BACKEND_DIR.parent / "docs" / "security" / "stream_outbound_ssrf.md").read_text()
        assert "### The Dropbox exemption" not in doc
        assert "`dropbox_adapter.py`" in doc

    def test_dropbox_fails_once_its_transport_is_dropped(self):
        source = (CLOUD_DIR / "dropbox_adapter.py").read_text()
        assert "transport=SSRFPinnedTransport(" in source
        assert not _unpinned_outbound(source)
        assert not _forbidden_outbound_nodes(source)
        unpinned = source.replace("transport=SSRFPinnedTransport(", "_unpinned=SSRFPinnedTransport(")
        assert _unpinned_outbound(unpinned)
        assert _forbidden_outbound_nodes(source.replace("# ssrf-ok:", "# (tag removed):"))

    @pytest.mark.parametrize("package", ["dropbox", "requests"])
    def test_the_dropbox_sdk_is_not_a_dependency(self, package):
        """The adapter speaks Dropbox's HTTP API on httpx (bead nponj).

        Neither the SDK nor ``requests`` is needed, and either would bring
        connections the pinned transport does not see.
        """
        requirements = (BACKEND_DIR / "requirements.txt").read_text().splitlines()
        pinned = {
            line.split("==", 1)[0].strip().lower()
            for line in requirements
            if line and not line[0].isspace() and not line.startswith("#")
        }
        assert pinned, "requirements.txt lists no packages; the parse is wrong"
        assert "httpx" in pinned
        assert package not in pinned

    def test_dispatcharr_clients_are_in_scope(self):
        """The Dispatcharr REST, login and WebSocket clients are scanned (bead 8mpbh)."""
        scanned = set(_adapter_modules())
        assert {BACKEND_DIR / name for name in _DISPATCHARR_CLIENTS} <= scanned

    @pytest.mark.parametrize("name", _PINNED_CLIENT_MODULES)
    def test_every_outbound_primitive_is_pinned(self, name):
        """A tagged import is not a pass: what the module calls is checked (bead 8mpbh)."""
        source = (BACKEND_DIR / name).read_text()
        assert not _unpinned_outbound(source)

    def test_the_real_client_fails_once_its_transport_is_dropped(self):
        """Red-before-green on the real module, not only on synthetic source."""
        source = (BACKEND_DIR / "dispatcharr_client.py").read_text()
        assert "transport=SSRFPinnedTransport(" in source
        unpinned = source.replace("transport=SSRFPinnedTransport(", "_unpinned=SSRFPinnedTransport(")
        assert _unpinned_outbound(unpinned)

    def test_provider_fetch_routers_are_in_scope(self):
        """The M3U and EPG routers' own provider fetches are scanned (bead nhwb1)."""
        scanned = set(_adapter_modules())
        assert {BACKEND_DIR / name for name in _PROVIDER_FETCH_MODULES} <= scanned
        assert set(_PROVIDER_FETCH_MODULES) <= set(_PINNED_CLIENT_MODULES)

    @pytest.mark.parametrize("name", _PROVIDER_FETCH_MODULES)
    def test_the_real_router_fails_once_it_fetches_on_its_own(self, name):
        """Red-before-green on the real routers: a plain client in place of stream_request."""
        source = (BACKEND_DIR / name).read_text()
        assert "stream_request(" in source
        assert _unpinned_outbound(source.replace("stream_request(", "httpx.AsyncClient().stream("))

    @pytest.mark.parametrize("name", _PROVIDER_FETCH_MODULES)
    def test_the_real_router_fails_once_its_httpx_import_is_untagged(self, name):
        source = (BACKEND_DIR / name).read_text()
        assert not _forbidden_outbound_nodes(source)
        assert _forbidden_outbound_nodes(source.replace("# ssrf-ok:", "# (tag removed):"))

    def test_the_real_websocket_fails_once_its_host_is_dropped(self):
        source = (BACKEND_DIR / "channel_stats_subscriber.py").read_text()
        assert "host=str(target.ip)" in source
        assert _unpinned_outbound(source.replace("host=str(target.ip), ", ""))

    @pytest.mark.parametrize("source", [
        # Aliased module and aliased members.
        "import httpx as hx\nhx.AsyncClient()\n",
        "from httpx import AsyncClient\nAsyncClient(timeout=1)\n",
        "from httpx import AsyncClient as C\nC()\n",
        "import httpx._client\nhttpx._client.AsyncClient()\n",
        "from httpx import *\n",
        # Module-level request helpers.
        "import httpx\nhttpx.get('http://h/')\n",
        "import httpx\nhttpx.post('http://h/')\n",
        "import httpx\nhttpx.request('GET', 'http://h/')\n",
        "import httpx\nhttpx.stream('GET', 'http://h/')\n",
        "from httpx import get as fetch\nfetch('http://h/')\n",
        # A client with the wrong transport, or none.
        "import httpx\nhttpx.AsyncClient(transport=httpx.AsyncHTTPTransport())\n",
        "import httpx\nhttpx.AsyncClient(transport=SSRFPinnedTransport)\n",
        "import httpx\nhttpx.AsyncClient(timeout=1)\n",
        "import httpx\nhttpx.Client(transport=Other())\n",
        # A client class or the module passed around as a value.
        "import httpx\nmake = httpx.AsyncClient\nmake(transport=SSRFPinnedTransport())\n",
        "import httpx\nfetch = getattr(httpx, 'get')\n",
        # The socket layer outside its one factory.
        "import httpx\ndef build():\n    return httpx.AsyncHTTPTransport()\n",
        "import httpx\nhttpx.MockTransport(handler)\n",
        # WebSocket connects without the checked address.
        "from websockets.asyncio.client import connect\nconnect('ws://h/')\n",
        "from websockets.asyncio.client import connect as c\nc('ws://h/', port=1)\n",
        "import websockets\nwebsockets.connect('ws://h/')\n",
        "import websockets.asyncio.client as wsc\nwsc.connect('ws://h/')\n",
        "class S:\n    def go(self):\n        return self._connect_factory('ws://h/')\n",
        "from websockets.asyncio.client import connect as c\nopen_ws = c\n",
        # stream_request handed a transport that is not the pinned one.
        "import httpx\nstream_request(url, transport=Other())\n",
        "import httpx\nstream_outbound.stream_request(url, transport=SSRFPinnedTransport)\n",
    ])
    def test_each_bypass_is_caught(self, source):
        """Every bypass named in the 8mpbh review is a finding (synthetic source)."""
        assert _unpinned_outbound(source), source

    def test_the_allowed_uses_pass(self):
        source = (
            "import httpx\n"
            "from websockets.asyncio.client import connect as _ws_connect\n"
            "LIMITS = httpx.Limits(max_connections=1)\n"
            "def _socket_transport() -> httpx.AsyncHTTPTransport:\n"
            "    return httpx.AsyncHTTPTransport(limits=LIMITS)\n"
            "class C:\n"
            "    def __init__(self, factory=None):\n"
            "        self._connect_factory = factory or _ws_connect\n"
            "        self.leases: dict[httpx.AsyncClient, int] = {}\n"
            "        self.http = httpx.AsyncClient(\n"
            "            timeout=httpx.Timeout(1.0),\n"
            "            transport=SSRFPinnedTransport(inner_factory=_socket_transport),\n"
            "        )\n"
            "    def fetch(self, url):\n"
            "        return stream_request(url, timeout=httpx.Timeout(1.0))\n"
            "    def fetch_pinned(self, url):\n"
            "        return stream_request(url, transport=SSRFPinnedTransport(mode=m))\n"
            "    def use(self, http: httpx.AsyncClient) -> httpx.Response:\n"
            "        try:\n"
            "            return self._connect_factory('ws://h/', host='1.2.3.4', port=1)\n"
            "        except (httpx.HTTPError, httpx.PoolTimeout):\n"
            "            raise\n"
        )
        assert _unpinned_outbound(source) == []

    # THE PROVISIONING-WRITER TESTS WERE DELETED HERE (2026-08-22).
    #
    # ``test_provisioning_writer_is_in_scope`` and
    # ``test_provisioning_writer_makes_no_raw_outbound_call`` asserted that
    # ``backend/tasks/dbas_sync_provisioning.py`` was scanned by this guard and
    # was clean. That module was the one-time credential-provisioning writer
    # (bead ``wd20y``), and the PO's 2026-08-22 ruling removed the whole feature:
    # provider credentials now cross on the ordinary sync cycle instead
    # (ADR-013 amendment (b)).
    #
    # The chokepoint property they protected is NOT weakened by their removal —
    # it moved rather than went away. The credential now leaves A through
    # ``tasks.dbas_sync_engine`` -> ``tasks.dbas_sync_client.make_remote_client``,
    # and both of those modules are in ``_SYNC_GLOB`` and are covered by
    # ``test_sync_module_is_in_scope`` above and by the module sweep. There is no
    # longer a second outbound path to guard.

    def test_sync_factory_has_no_outbound_primitive_and_the_guard_bites_on_it(self):
        """The sync factory imports no HTTP library at all (bead xgp4y).

        Its remote client is an ordinary DispatcharrClient on the shared
        SSRFPinnedTransport, so the module needs no ``# ssrf-ok:`` tag. Proves
        the guard still enforces on this module: add one untagged raw httpx
        import to its real source and the guard fires.
        """
        path = SYNC_DIR / "dbas_sync_client.py"
        assert path.exists(), f"sync factory not found at {path}"
        source = path.read_text()

        assert _ALLOW_TAG not in source, "the sync factory should need no SSRF allow-tag"
        assert not _forbidden_outbound_nodes(source), (
            "sync factory has an UNTAGGED raw outbound primitive — it must route "
            "through security.ssrf or tag the validated path '# ssrf-ok:'"
        )

        injected = "import httpx\n" + source
        assert _forbidden_outbound_nodes(injected), (
            "guard FAILED to flag a raw httpx import in the sync module — the "
            "chokepoint guard is not actually enforcing on it"
        )

    def test_baseline_does_not_grow_silently(self):
        """The pre-.8 baseline must not list modules that no longer have raw calls.

        Keeps the baseline honest: once bead .8 migrates an adapter, its raw
        outbound primitives disappear and it should be removed from
        ``_PRE_8_BASELINE``. If a baseline entry is already clean, fail so the
        stale entry gets pruned (otherwise a future regression in that file
        would be silently skipped).
        """
        stale = []
        for name in _PRE_8_BASELINE:
            path = CLOUD_DIR / name
            if not path.exists():
                stale.append(f"{name} (file missing)")
                continue
            if not _forbidden_outbound_nodes(path.read_text()):
                stale.append(f"{name} (no raw outbound left — remove from baseline)")
        assert not stale, (
            "pre-.8 SSRF baseline is stale; prune these entries: " + ", ".join(stale)
        )
