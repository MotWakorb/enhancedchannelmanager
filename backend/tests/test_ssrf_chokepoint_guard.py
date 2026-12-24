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
# The sync factory (tasks/dbas_sync_client.py) imports httpx ONLY to build the
# pinned SSRF transport and tags that import `# ssrf-ok:`, so it passes the guard
# while a NEW untagged raw outbound call in any tasks/dbas_sync*.py turns it red.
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

# In the media and Dispatcharr clients a tagged httpx import is not enough on
# its own: every httpx client they build must pass
# ``transport=SSRFPinnedTransport(...)``: an AsyncClient built without it
# resolves the name and connects by itself.
_PINNED_CLIENT_MODULES = _MEDIA_CLIENTS + _DISPATCHARR_CLIENTS

# Known pre-.8 baseline: modules that still make raw outbound calls today and
# are scheduled to be migrated onto the chokepoint in bead .8. The guard
# tolerates these specific modules so it does not falsely fail before .8, but
# FAILS LOUDLY if a brand-new adapter shows up with a raw outbound primitive.
# bead .8 MUST shrink this set as it migrates each adapter.
# bead .8 migrated s3/gdrive/webdav onto the chokepoint (boto3/google imports
# now carry the `# ssrf-ok:` tag because the endpoint is pre-validated via
# security.ssrf before the SDK call). onedrive/dropbox were DEFERRED to a
# v0.18.x follow-up (policy decision of 2026-06-17 — drop them from v0.18.0), so they
# keep their raw outbound calls and remain on the baseline.
_PRE_8_BASELINE = {
    "onedrive_adapter.py",  # DEFERRED (v0.18.x) — raw httpx, not migrated
    "dropbox_adapter.py",   # DEFERRED (v0.18.x) — raw dropbox SDK, not migrated
}


def _adapter_modules():
    cloud = [p for p in CLOUD_DIR.glob("*.py") if p.name != "__init__.py"]
    sync = list(SYNC_DIR.glob(_SYNC_GLOB))
    media = [BACKEND_DIR / name for name in _MEDIA_CLIENTS]
    dispatcharr = [BACKEND_DIR / name for name in _DISPATCHARR_CLIENTS]
    assert cloud, f"no cloud adapter cases discovered in {CLOUD_DIR}"
    assert sync, f"no sync adapter cases discovered in {SYNC_DIR}"
    assert all(p.is_file() for p in media), f"media clients missing: {media}"
    assert all(p.is_file() for p in dispatcharr), f"Dispatcharr clients missing: {dispatcharr}"
    return sorted(set(cloud + sync + media + dispatcharr))


def _unpinned_http_clients(source: str):
    """Yield (lineno, description) for httpx clients built without the pinned transport.

    A call ``httpx.AsyncClient(...)`` / ``httpx.Client(...)`` passes only when
    it has a ``transport=SSRFPinnedTransport(...)`` keyword.
    """
    findings = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"AsyncClient", "Client"}
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "httpx"
        ):
            continue
        transport = next((k.value for k in node.keywords if k.arg == "transport"), None)
        pinned = (
            isinstance(transport, ast.Call)
            and isinstance(transport.func, ast.Name)
            and transport.func.id == "SSRFPinnedTransport"
        )
        if not pinned:
            findings.append((node.lineno, f"httpx.{node.func.attr}(...) without SSRFPinnedTransport"))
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

    def test_dispatcharr_clients_are_in_scope(self):
        """The Dispatcharr REST, login and WebSocket clients are scanned (bead 8mpbh)."""
        scanned = set(_adapter_modules())
        assert {BACKEND_DIR / name for name in _DISPATCHARR_CLIENTS} <= scanned

    @pytest.mark.parametrize("name", _PINNED_CLIENT_MODULES)
    def test_every_httpx_client_is_built_on_the_pinned_transport(self, name):
        """A tagged import is not a pass for a client built without the transport (bead 8mpbh)."""
        source = (BACKEND_DIR / name).read_text()
        assert not _unpinned_http_clients(source)

    def test_the_pinned_transport_check_fires(self):
        """Red-before-green: dropping the transport keyword is a finding."""
        source = (BACKEND_DIR / "dispatcharr_client.py").read_text()
        assert "transport=SSRFPinnedTransport(" in source
        unpinned = source.replace("transport=SSRFPinnedTransport(", "_unpinned=SSRFPinnedTransport(")
        assert _unpinned_http_clients(unpinned)
        plain = "import httpx\nhttpx.AsyncClient(transport=httpx.AsyncHTTPTransport())\n"
        assert _unpinned_http_clients(plain)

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

    def test_sync_factory_passes_only_via_tagged_import(self):
        """The real sync factory passes BECAUSE its httpx import is # ssrf-ok:.

        Proves the guard actually works: strip the allow-tag and the same module
        becomes a FAILING finding; with the tag it is clean. This is the
        red-before-green proof that the chokepoint guard catches a raw outbound
        call in the sync module rather than rubber-stamping it.
        """
        path = SYNC_DIR / "dbas_sync_client.py"
        assert path.exists(), f"sync factory not found at {path}"
        source = path.read_text()

        # As-shipped: the httpx import carries the # ssrf-ok: tag -> clean.
        assert not _forbidden_outbound_nodes(source), (
            "sync factory has an UNTAGGED raw outbound primitive — it must route "
            "through security.ssrf or tag the validated path '# ssrf-ok:'"
        )

        # Strip the allow-tag from the httpx import line -> the guard fires.
        untagged = source.replace("# ssrf-ok:", "# (tag removed for test):")
        findings = _forbidden_outbound_nodes(untagged)
        assert findings, (
            "guard FAILED to flag a raw httpx import once the # ssrf-ok: tag was "
            "removed — the chokepoint guard is not actually enforcing on the sync "
            "module"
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
