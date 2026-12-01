"""bead enhancedchannelmanager-f88y3.11: ``routers/backup.py`` builds no
user-facing text from raw exception text.

WHAT WAS WRONG
--------------

None of the raw-exception-text AST guards covered ``routers/backup.py``, and
23 sites there rendered an exception into text that leaves the process:

* ``GET /api/backup/create`` and ``POST /api/backup/save`` answered any failure
  with ``"Failed to ... backup: %s" % str(e)``. Everything the artifact build
  raises lands there, including a ``BackupScrubError`` and any Dispatcharr
  client error, which names the request URL.
* the nine ``BackupScrubError`` messages in the journal.db scrub embedded the
  underlying sqlite error (``"... %s" % e``), and that text was what the two
  routes above returned.
* the legacy YAML restore's per-item warnings (``"Failed to create M3U account
  %s: %s" % (name, e)`` and six siblings) returned the raw Dispatcharr error,
  provider URL and all, in the ``restore-yaml`` response.
* the Dispatcharr-section gather put ``str(e)`` of a client-construction
  failure into the export's ``_warning``.
* the legacy manifest parse error, the restore-rollback error list, and two
  ``detail=str(e)`` sites on ECM's own fixed-text exceptions.

WHAT THIS PINS
--------------

The shared ``_exception_text_ast`` text guard (and its exemption rule) now
runs over this module. The routes and helpers that carried a rendering are
driven with an exception holding a REGISTERED secret and a credential URL
(the 3hob5 fixture), and the text that leaves the process is checked for every
fragment of both.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import routers.backup as backup_mod
from tests.security._exception_text_ast import HANDOFF_MARKER, LOCAL_TEXT_MARKER, Module
from tests.security.test_channel_pipeline_router_log_redaction import _raw_exception_text
from tests.security.test_channels_router_log_redaction import (
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
    _error,
)

ROUTER_SOURCE = Path(__file__).resolve().parents[2] / "routers" / "backup.py"
SECRET_TEXT = f"marker {REGISTERED} {UNREGISTERED_URL}"


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text[:400]!r}"


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------
def test_no_backup_router_text_carries_a_raw_exception():
    assert _raw_exception_text(ROUTER_SOURCE.read_text()) == []


def test_every_backup_local_text_exemption_names_its_reason():
    """A bare marker would make the exemption free; each must say why."""
    marked = [
        line for line in ROUTER_SOURCE.read_text().splitlines()
        if LOCAL_TEXT_MARKER in line
    ]
    assert marked, "the exemption is exercised, so its rule is pinned"
    assert all(line.split(LOCAL_TEXT_MARKER, 1)[1].strip() for line in marked)


# ---------------------------------------------------------------------------
# The routes, through the real app
# ---------------------------------------------------------------------------
def _scrub_error() -> Exception:
    """The shape the bead names: a ``BackupScrubError`` chained from sqlite."""
    try:
        try:
            raise sqlite3.OperationalError(SECRET_TEXT)
        except sqlite3.OperationalError as cause:
            raise backup_mod.BackupScrubError(
                "could not open the journal.db copy to scrub it: %s" % cause
            ) from cause
    except backup_mod.BackupScrubError as error:
        return error


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/backup/create"),
    ("POST", "/api/backup/save"),
], ids=["create", "save"])
@pytest.mark.parametrize("make_error", [_error, _scrub_error], ids=["upstream", "scrub"])
async def test_backup_build_failure_leaks_nothing(
    async_client, caplog, method, path, make_error,
):
    """The 500 body was already masked by main's sanitized HTTPException
    handler, so the response half of this held before the bead. The log half
    did not: ``logger.exception`` re-attached the raw traceback."""
    with patch("routers.backup._create_backup_zip", side_effect=make_error()):
        response = await async_client.request(method, path)

    assert response.status_code == 500, response.text
    _assert_clean(response.text)
    records = [r for r in caplog.records if r.name == "routers.backup"]
    assert records, "the failure is still logged"
    for record in records:
        _assert_clean(record.getMessage())
        assert record.exc_info is None or record.exc_info == (None, None, None)


# ---------------------------------------------------------------------------
# The journal.db scrub: BackupScrubError text
# ---------------------------------------------------------------------------
def test_scrub_open_failure_message_carries_no_sqlite_text(tmp_path):
    with patch.object(
        backup_mod.sqlite3, "connect", side_effect=sqlite3.OperationalError(SECRET_TEXT),
    ):
        with pytest.raises(backup_mod.BackupScrubError) as caught:
            backup_mod._scrub_journal_db_in_place(tmp_path / "journal.db")
    _assert_clean(str(caught.value))
    # The chain is kept for the server-side log.
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)


@pytest.mark.parametrize("failing_call", [1, 2], ids=["table_info", "select"])
def test_scrub_table_failure_message_carries_no_sqlite_text(failing_call):
    calls = {"n": 0}

    def _execute(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == failing_call:
            raise sqlite3.DatabaseError(SECRET_TEXT)
        result = MagicMock()
        result.__iter__ = lambda _self: iter([(0, "name")])
        return result

    cur = MagicMock()
    cur.execute.side_effect = _execute
    with pytest.raises(backup_mod.BackupScrubError) as caught:
        backup_mod._scrub_permitted_table_cells(cur, "channels")
    _assert_clean(str(caught.value))


# ---------------------------------------------------------------------------
# The legacy YAML restore's per-item warnings
# ---------------------------------------------------------------------------
def _hostile_client():
    client = MagicMock()
    for name in (
        "delete_m3u_account", "create_m3u_account",
        "delete_epg_source", "create_epg_source",
        "delete_channel_profile", "create_channel_profile",
        "create_stream_profile",
    ):
        setattr(client, name, AsyncMock(side_effect=_error()))
    existing = [{"id": 1, "name": "Existing"}]
    client.get_m3u_accounts = AsyncMock(return_value=existing)
    client.get_epg_sources = AsyncMock(return_value=existing)
    client.get_channel_profiles = AsyncMock(return_value=existing)
    client.get_stream_profiles = AsyncMock(return_value=[])
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "restorer",
    ["_restore_m3u_accounts", "_restore_epg_sources",
     "_restore_channel_profiles", "_restore_stream_profiles"],
)
async def test_restore_warnings_carry_no_raw_upstream_text(restorer, caplog):
    items = [{"id": 2, "name": "Restored"}]
    with patch("routers.backup.get_client", return_value=_hostile_client()):
        result = await getattr(backup_mod, restorer)(items)

    warnings = result["warnings"]
    assert any("Restored" in w for w in warnings), warnings
    for warning in warnings:
        _assert_clean(warning)
    # The chain still reaches the log, scrubbed.
    logged = [r.getMessage() for r in caplog.records if r.name == "routers.backup"]
    assert any("outer-marker" in m for m in logged), logged
    for message in logged:
        _assert_clean(message)


@pytest.mark.asyncio
async def test_restore_warning_keeps_the_upstream_status():
    """Positive control: an upstream refusal still says what the status was,
    so the scrub is not just replacing every reason with fixed text."""
    client = _hostile_client()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.create_m3u_account = AsyncMock(side_effect=RuntimeError(
        f"Create M3U account failed: 400 - name already exists {UNREGISTERED_URL}"
    ))
    with patch("routers.backup.get_client", return_value=client):
        result = await backup_mod._restore_m3u_accounts([{"name": "Restored"}])

    (warning,) = result["warnings"]
    assert warning.startswith("Failed to create M3U account Restored: ")
    assert "400" in warning
    assert "check server logs" not in warning
    _assert_clean(warning)


# ---------------------------------------------------------------------------
# The Dispatcharr-section gather's warning, written into the export
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_gather_client_failure_warning_is_fixed():
    with patch("routers.backup.get_client", side_effect=_error()):
        result = await backup_mod._gather_dispatcharr_sections({"m3u_accounts"})
    _assert_clean(result["_warning"])
    assert result["_warning"].startswith("Dispatcharr not connected")


# ---------------------------------------------------------------------------
# The per-section degraded stub (security review of f88y3.11, should-fix)
# ---------------------------------------------------------------------------
# ``_degraded_section(key, exc)`` built ``"Failed to fetch %s — %s" % (key,
# exc)``. The text guard could not see it: inside the helper ``exc`` is a
# parameter, not an ``except`` name. The stub is written into the export, and
# the credential-carrying artifact (``include_credentials``) skips the URL scrub.
@pytest.mark.asyncio
async def test_degraded_section_warning_carries_no_raw_text(caplog):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(side_effect=_error())
    with patch("routers.backup.get_client", return_value=client):
        result = await backup_mod._gather_dispatcharr_sections({"m3u_accounts"})

    warning = result["m3u_accounts"]["_warning"]
    assert warning.startswith("Failed to fetch m3u_accounts")
    _assert_clean(warning)
    logged = [r.getMessage() for r in caplog.records if r.name == "routers.backup"]
    assert any("outer-marker" in m for m in logged), logged
    for message in logged:
        _assert_clean(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("include_credentials", [False, True], ids=["redacted", "with-creds"])
async def test_degraded_section_never_reaches_the_export(include_credentials):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(side_effect=_error())
    with patch("routers.backup.get_client", return_value=client), \
            patch("routers.backup._gather_db_tables", return_value={}):
        yaml_text = await backup_mod.build_yaml_export(
            {"m3u_accounts"},
            include_credentials=include_credentials,
            verify_restorable=False,
            category="m3u_accounts",
        )
    assert "Failed to fetch m3u_accounts" in yaml_text
    _assert_clean(yaml_text)


@pytest.mark.asyncio
async def test_degraded_section_keeps_the_upstream_status():
    client = MagicMock()
    client.get_epg_sources = AsyncMock(side_effect=RuntimeError(
        f"Get EPG sources failed: 503 - unavailable {UNREGISTERED_URL}"
    ))
    with patch("routers.backup.get_client", return_value=client):
        result = await backup_mod._gather_dispatcharr_sections({"epg_sources"})
    warning = result["epg_sources"]["_warning"]
    assert "503" in warning
    _assert_clean(warning)


# ---------------------------------------------------------------------------
# The guard's widening: exceptions handed whole to a helper
# ---------------------------------------------------------------------------
_HELPER_RENDERS = '''
def _helper(key, exc):
    return {"w": "failed %s: %s" % (key, exc)}

def route():
    try:
        pass
    except Exception as e:
        return _helper("k", e)
'''

_HELPER_RENDERS_TWO_DEEP = '''
def _inner(err):
    return f"x {err}"

def _outer(exc):
    return _inner(exc)

def route():
    try:
        pass
    except Exception as e:
        return _outer(e)
'''

_HELPER_REDACTS = '''
def _helper(key, exc):
    return "failed %s: %s" % (key, upstream_error_detail(exc) or "fixed")

def route():
    try:
        pass
    except Exception as e:
        return _helper("k", e)
'''


def test_text_guard_follows_an_exception_into_a_module_helper():
    assert _raw_exception_text(_HELPER_RENDERS) == ["3: % exc"]
    assert _raw_exception_text(_HELPER_RENDERS_TWO_DEEP) == ["3: f-string {err}"]
    assert _raw_exception_text(_HELPER_REDACTS) == []


@pytest.mark.parametrize(("body", "expected"), [
    ("errors.append(e)", ["5: append(e)"]),
    ("result = Wrapper(e)", ["5: Wrapper(e)"]),
    ("result = store(key='k', error=e)", ["5: store(error=e)"]),
    ("errors.append(e)  # exception-handoff: test reason", []),
    ("result = upstream_error_detail(e)", []),
    ("result = isinstance(e, KeyError)", []),
    ("logger.warning('x %s', e)", []),
    ("raise Wrapper('fixed') from e", []),
    ("result = e.status_code", []),
])
def test_handoff_guard_bites(body, expected):
    """The body sits on line 5 of the sample."""
    source = f"def route():\n  try:\n    pass\n  except Exception as e:\n    {body}\n"
    module = Module(source)
    found = [f"{lineno}: {label}" for lineno, label in module.unsafe_handoffs(module.tree)]
    assert found == expected


def test_no_backup_router_call_hands_off_an_unclassified_exception():
    module = Module(ROUTER_SOURCE.read_text())
    assert module.unsafe_handoffs(module.tree) == []


def test_every_backup_handoff_exemption_names_its_reason():
    marked = [
        line for line in ROUTER_SOURCE.read_text().splitlines()
        if HANDOFF_MARKER in line
    ]
    assert marked, "the exemption is exercised, so its rule is pinned"
    assert all(line.split(HANDOFF_MARKER, 1)[1].strip() for line in marked)


# ---------------------------------------------------------------------------
# The restore-rollback error list
# ---------------------------------------------------------------------------
def test_rollback_error_carries_no_raw_exception_text(tmp_path):
    record = {
        "target": tmp_path / "settings.json",
        "backup": None,
        "installed": True,
        "identity": None,
    }
    with patch("routers.backup._path_exists", side_effect=RuntimeError(SECRET_TEXT)):
        with pytest.raises(RuntimeError) as caught:
            backup_mod._rollback_restore_swaps([record])
    assert "Restore rollback could not be verified" in str(caught.value)
    _assert_clean(str(caught.value))
