"""An EPG source restore checks the archived URL's scheme the way Save does (bead nnvl1).

``POST`` and ``PATCH /api/epg/sources`` refuse a non-empty URL whose scheme is
not http or https (``config.validate_url_scheme``). The YAML section restore
(``routers.backup._restore_epg_sources``) and the DBAS importer
(``dbas.importers.epg_sources.import_epg_sources``) sent archived URLs to
Dispatcharr unchecked, and Dispatcharr fetches them. A refused row is skipped
with an operator note that names the source, never the URL; an http(s) row is
restored as before.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import url_scheme_refusal
from dbas.importers.epg_sources import import_epg_sources
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
    SkipReason,
)
from routers import backup as backup_mod

REFUSED_URLS = [
    "file:///etc/passwd",
    "gopher://guide.example.test:70/_x",
    "javascript:alert(1)",
    "ftp://guide.example.test/guide.xml",
]
ACCEPTED_URLS = ["http://guide.example.test/guide.xml", "HTTPS://guide.example.test/g.xml"]


def _row(url, name="Guide One"):
    return {"id": 4, "name": name, "source_type": "xmltv", "url": url}


@pytest.mark.parametrize("url", REFUSED_URLS + [42, ["http://x"], {"u": 1}])
def test_the_shared_check_refuses_what_save_refuses(url):
    assert url_scheme_refusal(url) is not None


@pytest.mark.parametrize("url", ACCEPTED_URLS)
def test_the_shared_check_accepts_http_and_https(url):
    assert url_scheme_refusal(url) is None


# ---------------------------------------------------------------------------
# YAML section restore
# ---------------------------------------------------------------------------
def _yaml_client():
    client = MagicMock()
    client.get_epg_sources = AsyncMock(return_value=[])
    client.delete_epg_source = AsyncMock(return_value=None)
    client.create_epg_source = AsyncMock(return_value={"id": 9})
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("url", REFUSED_URLS + [42])
async def test_yaml_restore_skips_a_refused_url_with_a_note_naming_the_source(url):
    client = _yaml_client()
    with patch("routers.backup.get_client", return_value=client):
        result = await backup_mod._restore_epg_sources([_row(url, "Bad Guide"), _row(ACCEPTED_URLS[0])])

    [created] = [call.args[0] for call in client.create_epg_source.await_args_list]
    assert created["name"] == "Guide One"
    [warning] = result["warnings"]
    assert "Bad Guide" in warning
    assert "not restored" in warning
    if isinstance(url, str):
        assert url not in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ACCEPTED_URLS + ["", None])
async def test_yaml_restore_keeps_http_https_and_empty_urls(url):
    client = _yaml_client()
    with patch("routers.backup.get_client", return_value=client):
        result = await backup_mod._restore_epg_sources([_row(url)])
    client.create_epg_source.assert_awaited_once()
    assert result["warnings"] == []


# ---------------------------------------------------------------------------
# DBAS importer
# ---------------------------------------------------------------------------
def _dbas_client(existing=None):
    client = AsyncMock()
    client.get_epg_sources = AsyncMock(return_value=existing or [])
    client.create_epg_source = AsyncMock(side_effect=lambda payload: {"id": 801, **payload})
    client.update_epg_source = AsyncMock(return_value={})
    return client


async def _import(rows, client, *, is_dry_run=False, repair_blank_addresses=False):
    report = RestoreReport(is_dry_run=is_dry_run)
    await import_epg_sources(
        archive_sources=rows,
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="nnvl1"),
        remap=IdRemapTable(),
        is_dry_run=is_dry_run,
        repair_blank_addresses=repair_blank_addresses,
    )
    return report


@pytest.mark.asyncio
@pytest.mark.parametrize("url", REFUSED_URLS + [42])
async def test_dbas_restore_skips_a_refused_url_with_a_note_naming_the_source(url):
    client = _dbas_client()
    report = await _import([_row(url, "Bad Guide")], client)

    client.create_epg_source.assert_not_called()
    cat = report.category(EntityType.EPG_SOURCE)
    assert cat.created == 0
    # Skipped, not failed: a failed count rolls the whole restore back.
    assert cat.failed == 0
    assert cat.skipped == 1
    [skip] = cat.skip_details
    assert skip.reason == SkipReason.URL_REFUSED
    assert skip.label == "Bad Guide"
    [note] = report.notes
    assert "Bad Guide" in note
    if isinstance(url, str):
        assert url not in report.model_dump_json()


@pytest.mark.asyncio
async def test_dbas_dry_run_predicts_the_skip_and_counts_no_failure():
    client = _dbas_client()
    report = await _import([_row("file:///etc/passwd", "Bad Guide")], client, is_dry_run=True)

    cat = report.category(EntityType.EPG_SOURCE)
    assert cat.would_create == 0
    assert cat.would_skip == 1
    assert cat.failed == 0
    [note] = report.notes
    assert "would not be restored" in note


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ACCEPTED_URLS)
async def test_dbas_restore_creates_an_http_or_https_row(url):
    client = _dbas_client()
    report = await _import([_row(url)], client)

    client.create_epg_source.assert_awaited_once()
    assert client.create_epg_source.await_args.args[0]["url"] == url
    assert report.category(EntityType.EPG_SOURCE).created == 1
    assert report.notes == []


@pytest.mark.asyncio
async def test_sync_repair_never_writes_a_refused_url_onto_an_existing_source():
    """The sync path fills in a blank address on a matched source; a refused
    scheme is not written there either."""
    existing = [{"id": 55, "name": "Guide One", "source_type": "xmltv", "url": ""}]
    client = _dbas_client(existing)
    report = await _import([_row("file:///etc/passwd")], client, repair_blank_addresses=True)

    client.update_epg_source.assert_not_called()
    client.create_epg_source.assert_not_called()
    assert any("Guide One" in note for note in report.notes)
    assert "file:///etc/passwd" not in report.model_dump_json()


@pytest.mark.asyncio
async def test_sync_repair_still_writes_an_http_url_onto_an_existing_source():
    existing = [{"id": 55, "name": "Guide One", "source_type": "xmltv", "url": ""}]
    client = _dbas_client(existing)
    await _import([_row(ACCEPTED_URLS[0])], client, repair_blank_addresses=True)

    client.update_epg_source.assert_awaited_once_with(55, {"url": ACCEPTED_URLS[0]})
