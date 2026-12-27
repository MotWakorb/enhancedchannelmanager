"""Google Drive and Dropbox list every page of a folder (bead ine6c).

``list_files`` read only the first page: Google Drive's ``files.list``
answers 100 files a page by default and names the next in
``nextPageToken``; Dropbox's ``files_list_folder`` sets ``has_more`` and a
``cursor`` for ``files_list_folder_continue``. Retention over the first page
under-counted a large backup folder.

Now both follow every page, as OneDrive does (bead 3nwcs):

* a failed page, or a next-page marker of the wrong type, lists nothing, so
  retention prunes nothing that run;
* paging stops after ``_MAX_LIST_PAGES`` pages with a warning and the names so
  far. Retention over such a subset prunes only files it would also prune over
  the whole folder;
* a name repeated across pages is listed once.

Dropbox stays unsupported (nponj); only its listing is fixed. No network:
Google's endpoints (``tests/_fake_google_drive.py``, bead 9buo8) and the
Dropbox client are in-memory fakes.
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs

import httpx
import pytest

from cloud_storage import dropbox_adapter, gdrive_adapter, get_adapter
from dbas import retention
from tests._fake_google_drive import FakeDrive, fake_drive  # noqa: F401 -- fake_drive is a fixture
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _name(days_ago: int) -> str:
    return "ecm-backup-%s.zip" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


class Boom(Exception):
    pass


# ---------------------------------------------------------------------------
# Google Drive
# ---------------------------------------------------------------------------

class PagedDrive(FakeDrive):
    """Google's fake (bead 9buo8) whose Folder ID listing answers ``pages`` of names.

    ``tokens`` overrides the ``nextPageToken`` a page returns, by page index;
    ``fail_at`` makes that page answer HTTP 500 with ``page N failed``.
    """

    def __init__(self, pages, tokens=None, fail_at=None, endless=False):
        super().__init__()
        self.pages = pages
        self.tokens = tokens or {}
        self.fail_at = fail_at
        self.endless = endless
        self.calls: list[dict] = []
        self.deleted: list[str] = []
        self._ids: dict[str, str] = {}
        self.overrides["list"] = self._paged_list
        self.overrides["delete"] = self._paged_delete

    def _paged_list(self, request):
        params = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        self.calls.append({
            "q": params["q"], "fields": params["fields"],
            "pageToken": params.get("pageToken"), "pageSize": int(params["pageSize"]),
        })
        q = params["q"]
        if "name='" in q:
            # delete's lookup of one file by name
            name = q.split("name='", 1)[1].split("'", 1)[0]
            fid = self._ids.setdefault(name, "id%d" % len(self._ids))
            return httpx.Response(200, json={"files": [{"id": fid}]})
        token = params.get("pageToken")
        index = 0 if token is None else int(token.removeprefix("p"))
        if index == self.fail_at:
            return httpx.Response(500, text="page %d failed" % index)
        if self.endless:
            return httpx.Response(200, json={
                "files": [{"name": "f%d" % index}], "nextPageToken": "p%d" % (index + 1),
            })
        body = {"files": [{"name": n} for n in self.pages[index]]}
        token = self.tokens.get(index, "p%d" % (index + 1) if index + 1 < len(self.pages) else None)
        if token is not None:
            body["nextPageToken"] = token
        return httpx.Response(200, json=body)

    def _paged_delete(self, request):
        fid = request.url.path.rsplit("/", 1)[1]
        self.deleted.append(next(name for name, i in self._ids.items() if i == fid))
        return httpx.Response(204)


@pytest.fixture
def gdrive(fake_drive):
    """``make(drive)``: a real GDriveAdapter on ``drive`` at the socket layer."""
    def make(drive):
        return fake_drive(drive).adapter()
    return make


def _listing_calls(drive):
    return [c for c in drive.calls if "name='" not in c["q"]]


@pytest.mark.asyncio
async def test_gdrive_follows_every_page(gdrive):
    drive = PagedDrive([["a.zip", "b.zip"], ["c.zip"], ["d.zip"]])

    names = await gdrive(drive).list_files("")

    assert names == ["a.zip", "b.zip", "c.zip", "d.zip"]
    calls = _listing_calls(drive)
    assert [c["pageToken"] for c in calls] == [None, "p1", "p2"]
    assert all("nextPageToken" in c["fields"] for c in calls)
    assert all("files(name)" in c["fields"] for c in calls)
    # Drive's largest page, so a big folder takes as few calls as it can.
    assert {c["pageSize"] for c in calls} == {1000}


@pytest.mark.asyncio
async def test_gdrive_lists_a_name_repeated_across_pages_once(gdrive):
    drive = PagedDrive([["a.zip", "b.zip"], ["b.zip", "c.zip"]])

    assert await gdrive(drive).list_files("") == ["a.zip", "b.zip", "c.zip"]


@pytest.mark.asyncio
async def test_gdrive_a_failed_page_lists_nothing(gdrive, caplog):
    drive = PagedDrive([["a.zip"], ["b.zip"], ["c.zip"]], fail_at=1)

    with caplog.at_level(logging.WARNING):
        names = await gdrive(drive).list_files("")

    assert names == []
    assert "page 1 failed" not in caplog.text
    assert "HTTPStatusError" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [123, ["p1"], {"t": "p1"}, 1.5, True])
async def test_gdrive_a_next_page_token_that_is_not_text_lists_nothing(gdrive, token):
    drive = PagedDrive([["a.zip"], ["b.zip"]], tokens={0: token})

    names = await gdrive(drive).list_files("")

    assert names == []
    assert len(_listing_calls(drive)) == 1


@pytest.mark.asyncio
async def test_gdrive_an_empty_next_page_token_ends_the_listing(gdrive):
    drive = PagedDrive([["a.zip"], ["b.zip"]], tokens={0: ""})

    assert await gdrive(drive).list_files("") == ["a.zip"]


@pytest.mark.asyncio
async def test_gdrive_stops_after_the_page_cap_with_a_warning(gdrive, monkeypatch, caplog):
    monkeypatch.setattr(gdrive_adapter, "_MAX_LIST_PAGES", 5)
    drive = PagedDrive([], endless=True)

    with caplog.at_level(logging.WARNING):
        names = await gdrive(drive).list_files("")

    assert names == ["f0", "f1", "f2", "f3", "f4"]
    assert len(_listing_calls(drive)) == 5
    assert "stopped after 5 pages" in caplog.text


def test_gdrive_page_cap_matches_onedrive():
    from cloud_storage import onedrive_adapter

    assert gdrive_adapter._MAX_LIST_PAGES == onedrive_adapter._MAX_LIST_PAGES == 100


# ---------------------------------------------------------------------------
# Dropbox
# ---------------------------------------------------------------------------

class PagedDropbox:
    """``files_list_folder`` answers page 0; ``..._continue(cursor)`` the rest."""

    def __init__(self, pages, cursors=None, has_more=None, fail_at=None, endless=False):
        self.pages = pages
        self.cursors = cursors or {}
        self.has_more = has_more or {}
        self.fail_at = fail_at
        self.endless = endless
        self.calls: list[tuple[str, str]] = []

    def _page(self, index):
        if index == self.fail_at:
            raise Boom("page %d failed" % index)
        if self.endless:
            return SimpleNamespace(
                entries=[SimpleNamespace(name="f%d" % index)],
                has_more=True, cursor="c%d" % (index + 1),
            )
        more = self.has_more.get(index, index + 1 < len(self.pages))
        return SimpleNamespace(
            entries=[SimpleNamespace(name=n) for n in self.pages[index]],
            has_more=more,
            cursor=self.cursors.get(index, "c%d" % (index + 1)),
        )

    def files_list_folder(self, path):
        self.calls.append(("list", path))
        return self._page(0)

    def files_list_folder_continue(self, cursor):
        self.calls.append(("continue", cursor))
        return self._page(int(cursor.removeprefix("c")))

    def files_delete_v2(self, path):
        self.calls.append(("delete", path))


@pytest.fixture
def dropbox(monkeypatch):
    monkeypatch.setitem(sys.modules, "dropbox", MagicMock(name="dropbox"))

    def make(client):
        adapter = get_adapter("dropbox", {"access_token": "synthetic-dropbox-token"})
        adapter._get_client = lambda: client
        return adapter
    return make


@pytest.mark.asyncio
async def test_dropbox_follows_has_more_through_the_cursor(dropbox):
    client = PagedDropbox([["a.zip", "b.zip"], ["c.zip"], ["d.zip"]])

    names = await dropbox(client).list_files("ecm")

    assert names == ["a.zip", "b.zip", "c.zip", "d.zip"]
    assert client.calls == [("list", "/ecm"), ("continue", "c1"), ("continue", "c2")]


@pytest.mark.asyncio
async def test_dropbox_lists_a_name_repeated_across_pages_once(dropbox):
    client = PagedDropbox([["a.zip", "b.zip"], ["b.zip", "c.zip"]])

    assert await dropbox(client).list_files("ecm") == ["a.zip", "b.zip", "c.zip"]


@pytest.mark.asyncio
async def test_dropbox_a_failed_continue_lists_nothing(dropbox, caplog):
    client = PagedDropbox([["a.zip"], ["b.zip"], ["c.zip"]], fail_at=2)

    with caplog.at_level(logging.WARNING):
        names = await dropbox(client).list_files("ecm")

    assert names == []
    # Dropbox logs the category and the scrubbed detail (bead uhk8o).
    assert "Dropbox request failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, 7, ["c1"], b"c1", ""])
async def test_dropbox_more_pages_without_a_text_cursor_lists_nothing(dropbox, cursor):
    client = PagedDropbox([["a.zip"], ["b.zip"]], cursors={0: cursor})

    names = await dropbox(client).list_files("ecm")

    assert names == []
    assert client.calls == [("list", "/ecm")]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_more", [None, MagicMock(), "yes", 1])
async def test_dropbox_only_a_true_has_more_asks_for_another_page(dropbox, has_more):
    client = PagedDropbox([["a.zip"], ["b.zip"]], has_more={0: has_more})

    names = await dropbox(client).list_files("ecm")

    assert names == ["a.zip"]
    assert client.calls == [("list", "/ecm")]


@pytest.mark.asyncio
async def test_dropbox_stops_after_the_page_cap_with_a_warning(dropbox, monkeypatch, caplog):
    monkeypatch.setattr(dropbox_adapter, "_MAX_LIST_PAGES", 4)
    client = PagedDropbox([], endless=True)

    with caplog.at_level(logging.WARNING):
        names = await dropbox(client).list_files("")

    assert names == ["f0", "f1", "f2", "f3"]
    assert len(client.calls) == 4
    assert "stopped after 4 pages" in caplog.text


def test_dropbox_page_cap_matches_onedrive():
    from cloud_storage import onedrive_adapter

    assert dropbox_adapter._MAX_LIST_PAGES == onedrive_adapter._MAX_LIST_PAGES


# ---------------------------------------------------------------------------
# Retention over a paged listing
# ---------------------------------------------------------------------------

async def _prune(adapter, last_n=2):
    return await retention.prune_cloud_destination(
        adapter=adapter, remote_dir="", dest_name="Office target",
        verified_success=True, last_n=last_n, max_age_days=3650, now=_NOW,
    )


@pytest.fixture
def _quiet_journal(monkeypatch):
    monkeypatch.setattr(retention.journal, "log_entry", MagicMock())


# The newest backups are on the last page. Over the first page alone,
# retention keeps days 5 and 4 and prunes nothing; over every page it prunes
# days 2 to 5.
_PAGES = [[_name(5), _name(4)], [_name(3), _name(2)], [_name(1), _name(0)]]


@pytest.mark.asyncio
async def test_retention_over_gdrive_counts_every_page(gdrive, _quiet_journal):
    drive = PagedDrive(_PAGES)

    summary = await _prune(gdrive(drive))

    assert summary == {"deleted": 4, "failed": 0, "skipped_reason": None}
    assert sorted(drive.deleted) == sorted(_name(d) for d in (2, 3, 4, 5))


@pytest.mark.asyncio
async def test_retention_over_a_failed_gdrive_page_deletes_nothing(gdrive, _quiet_journal):
    drive = PagedDrive(_PAGES, fail_at=2)

    summary = await _prune(gdrive(drive))

    assert summary["deleted"] == 0
    assert drive.deleted == []


@pytest.mark.asyncio
async def test_retention_over_dropbox_counts_every_page(dropbox, _quiet_journal):
    client = PagedDropbox(_PAGES)

    summary = await _prune(dropbox(client))

    assert summary == {"deleted": 4, "failed": 0, "skipped_reason": None}
    deleted = [p for op, p in client.calls if op == "delete"]
    assert sorted(deleted) == sorted("/" + _name(d) for d in (2, 3, 4, 5))


@pytest.mark.asyncio
async def test_retention_over_a_failed_dropbox_page_deletes_nothing(dropbox, _quiet_journal):
    client = PagedDropbox(_PAGES, fail_at=1)

    summary = await _prune(dropbox(client))

    assert summary["deleted"] == 0
    assert [op for op, _p in client.calls if op == "delete"] == []
