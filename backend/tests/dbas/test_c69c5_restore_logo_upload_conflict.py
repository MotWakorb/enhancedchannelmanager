"""A DBAS restore or sync upload that Dispatcharr refuses with 409 (bead
enhancedchannelmanager-c69c5).

Dispatcharr 0.30+ refuses ``POST /api/channels/logos/upload/`` when
``/data/logos/<file>`` exists and ``overwrite`` is not sent. The importer
already avoids every file name the destination's logo LIST shows (bead
…-5j4sd), so a 409 here means a file on disk that no listed logo row points at
(an orphan file, or a row the list did not return). ECM cannot see that file's
image, so the restore:

* never sends ``overwrite`` — that could replace an image some other logo
  shows;
* never reuses the file — that would bind the archived logo's channels to an
  image that may not be theirs (the v74pe / 5j4sd defect);
* uploads under the next free name instead, the same disambiguation 5j4sd uses.

Pre-0.30 servers never 409, so their path is unchanged.
"""
from __future__ import annotations

import base64
from unittest.mock import AsyncMock

import pytest

from dbas.importers.logos import import_logos
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
)
from dispatcharr_client import LogoFileExistsError

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_PNG_B64 = base64.b64encode(_PNG).decode("ascii")


def _archived(*, src_id=7, name="ESPN", filename="espn.png"):
    return {
        "id": src_id, "name": name, "filename": filename,
        "content_b64": _PNG_B64, "content_type": "image/png",
    }


def _client(on_disk: set[str]):
    """A destination whose list shows no logos but whose disk holds ``on_disk``."""
    client = AsyncMock()
    client.get_all_logos_paginated = AsyncMock(return_value=[])
    counter = {"n": 900}

    async def _upload(name, filename, content, content_type, **kwargs):
        assert "overwrite" not in kwargs, "a restore must never ask to overwrite"
        if filename.lower() in on_disk:
            raise LogoFileExistsError(filename)
        on_disk.add(filename.lower())
        counter["n"] += 1
        return {"id": counter["n"], "name": name, "url": "/data/logos/%s" % filename}

    client.upload_logo_file = AsyncMock(side_effect=_upload)
    client.create_logo = AsyncMock(return_value={"id": 950})
    return client


async def _import(archive, client, *, is_dry_run=False):
    report = RestoreReport(is_dry_run=is_dry_run)
    remap = IdRemapTable()
    result = await import_logos(
        archive_logos=archive, client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="t"), remap=remap, is_dry_run=is_dry_run,
    )
    return report, remap, result


def _filenames(client):
    return [call.args[1] for call in client.upload_logo_file.await_args_list]


@pytest.mark.asyncio
async def test_a_409_uploads_under_the_next_free_name():
    client = _client({"espn.png"})
    report, remap, _ = await _import([_archived()], client)

    cat = report.category(EntityType.LOGO)
    assert cat.created == 1
    assert cat.failed == 0
    assert report.logo_misses == 0
    assert _filenames(client) == ["espn.png", "espn-7.png"]
    assert remap.resolve(EntityType.LOGO, 7) == 901


@pytest.mark.asyncio
async def test_repeated_409s_keep_disambiguating():
    client = _client({"espn.png", "espn-7.png"})
    report, remap, _ = await _import([_archived()], client)

    assert report.category(EntityType.LOGO).created == 1
    assert _filenames(client) == ["espn.png", "espn-7.png", "espn-7-2.png"]
    assert remap.resolve(EntityType.LOGO, 7) == 901


@pytest.mark.asyncio
async def test_a_logo_that_never_finds_a_free_name_fails_cleanly():
    client = AsyncMock()
    client.get_all_logos_paginated = AsyncMock(return_value=[])

    async def _always_taken(name, filename, content, content_type, **kwargs):
        raise LogoFileExistsError(filename)

    client.upload_logo_file = AsyncMock(side_effect=_always_taken)
    report, remap, _ = await _import([_archived()], client)

    cat = report.category(EntityType.LOGO)
    assert cat.created == 0
    assert cat.failed == 1
    # Bounded: it gives up rather than looping.
    assert 1 < client.upload_logo_file.await_count <= 5
    detail = cat.failure_details[0]
    assert "espn" not in detail.message.lower()  # never the filename
    assert "already" in detail.message.lower()
    assert remap.resolve(EntityType.LOGO, 7) is None


@pytest.mark.asyncio
async def test_the_dry_run_predicts_the_same_create():
    report, _, _ = await _import([_archived()], _client({"espn.png"}), is_dry_run=True)
    assert report.category(EntityType.LOGO).would_create == 1


@pytest.mark.asyncio
async def test_a_pre_030_server_uploads_once_as_before():
    client = _client(set())
    report, remap, _ = await _import([_archived()], client)
    assert _filenames(client) == ["espn.png"]
    assert report.category(EntityType.LOGO).created == 1
