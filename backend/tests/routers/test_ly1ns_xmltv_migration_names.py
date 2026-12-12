"""XMLTV migration errors name the source, not its ID number (enhancedchannelmanager-ly1ns).

The EPG migration preview and apply load each XMLTV source's channel header.
Their errors reach the operator as the 4xx/502 detail, and read "XMLTV source
4471 has no downloadable URL" and the like. They now name the source; with no
usable name they say so in words.
"""
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException

from tests.routers.test_epg import _FakeEPGHTTPClient

SOURCE_ID = 4471


async def _detail(source, content=None):
    from routers.epg import _load_xmltv_migration_index

    patches = []
    if content is not None:
        patches.append(patch(
            "routers.epg.httpx.AsyncClient",
            return_value=_FakeEPGHTTPClient({source["url"]: content}),
        ))
    for p in patches:
        p.start()
    try:
        with pytest.raises(HTTPException) as exc:
            await _load_xmltv_migration_index(source)
    finally:
        for p in patches:
            p.stop()
    return exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("name, phrase", [
    ("TV Guide", "XMLTV source 'TV Guide'"),
    (None, "XMLTV source with no name"),
    ("  ", "XMLTV source with no name"),
])
async def test_no_url_names_the_source(name, phrase):
    detail = await _detail({"id": SOURCE_ID, "name": name, "url": None})
    assert detail == f"{phrase} has no downloadable URL."
    assert str(SOURCE_ID) not in detail


@pytest.mark.asyncio
async def test_invalid_header_names_the_source():
    url = "https://epg.test/bad.xml"
    detail = await _detail(
        {"id": SOURCE_ID, "name": "TV Guide", "url": url},
        content=b"<tv><channel id='1'><lcn>1</lcn></chan<programme/></tv>",
    )
    assert detail == "XMLTV source 'TV Guide' channel header is invalid."


@pytest.mark.asyncio
async def test_no_mappings_names_the_source():
    url = "https://epg.test/empty.xml"
    detail = await _detail(
        {"id": SOURCE_ID, "name": "TV Guide", "url": url},
        content=b"<tv><channel id='1'><display-name>x</display-name></channel><programme/></tv>",
    )
    assert detail == "XMLTV source 'TV Guide' contains no LCN/Gracenote mappings."


@pytest.mark.asyncio
async def test_unreadable_source_names_the_source():
    from routers.epg import _load_xmltv_migration_index

    class _Failing(_FakeEPGHTTPClient):
        def stream(self, method, url, *args, **kwargs):
            raise httpx.ConnectError("down", request=httpx.Request(method, url))

    url = "https://epg.test/down.xml"
    with patch("routers.epg.httpx.AsyncClient", return_value=_Failing({})):
        with pytest.raises(HTTPException) as exc:
            await _load_xmltv_migration_index({"id": SOURCE_ID, "name": "TV Guide", "url": url})
    assert exc.value.status_code == 502
    assert exc.value.detail == "Could not read XMLTV source 'TV Guide'."
