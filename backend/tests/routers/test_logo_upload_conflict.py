"""``POST /api/channels/logos/upload`` when Dispatcharr already holds the file
name (bead enhancedchannelmanager-c69c5).

Dispatcharr 0.30+ answers 409 when ``/data/logos/<file>`` exists and the upload
does not say ``overwrite``. The Logo Manager upload is an operator choosing an
image, so ECM:

* reuses the existing logo when its bytes are the ones being uploaded (the
  file is already present; nothing to replace);
* otherwise answers 409 naming the file, so the UI can ask before replacing an
  image other channels may show;
* forwards ``overwrite=true`` only when the operator confirmed the replace.

On a pre-0.30 server the upload never 409s and these paths do not run.
"""
from unittest.mock import AsyncMock, patch

import pytest

from dispatcharr_client import LogoFileExistsError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
OTHER_PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 32
EXISTING = {
    "id": 44,
    "name": "espn",
    "url": "/data/logos/espn.png",
    "cache_url": "http://dispatcharr:9191/api/channels/logos/44/cache/",
}


def _files(content=PNG):
    return {"file": ("espn.png", content, "image/png")}


def _client(**overrides):
    client = AsyncMock()
    client.upload_logo_file = AsyncMock(
        side_effect=overrides.get("upload", LogoFileExistsError("espn.png"))
    )
    client.find_logo_by_url = AsyncMock(return_value=overrides.get("existing", EXISTING))
    client.fetch_logo_image = AsyncMock(return_value=overrides.get("existing_bytes", PNG))
    return client


@pytest.mark.asyncio
async def test_identical_existing_file_is_reused(async_client):
    client = _client()
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 44
    client.find_logo_by_url.assert_awaited_once_with("/data/logos/espn.png")
    client.fetch_logo_image.assert_awaited_once()
    assert client.fetch_logo_image.await_args.args[0] == 44
    # Only one upload attempt, and it did not ask to overwrite.
    client.upload_logo_file.assert_awaited_once()
    assert client.upload_logo_file.await_args.kwargs.get("overwrite") is False


@pytest.mark.asyncio
async def test_different_existing_file_answers_409_naming_the_file(async_client):
    client = _client(existing_bytes=OTHER_PNG)
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "espn.png" in detail
    assert "already" in detail.lower()
    client.upload_logo_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_existing_file_without_a_row_answers_409(async_client):
    client = _client(existing=None)
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 409
    client.fetch_logo_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreadable_existing_image_answers_409_not_reuse(async_client):
    client = _client(existing_bytes=None)
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_lookup_failure_answers_409_not_500(async_client):
    client = _client()
    client.find_logo_by_url = AsyncMock(side_effect=RuntimeError("boom"))
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_confirmed_replace_forwards_overwrite(async_client):
    replaced = dict(EXISTING)
    client = _client(upload=None)
    client.upload_logo_file = AsyncMock(return_value=replaced)
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post(
            "/api/channels/logos/upload", files=_files(), data={"overwrite": "true"}
        )

    assert response.status_code == 200
    assert client.upload_logo_file.await_args.kwargs["overwrite"] is True
    client.find_logo_by_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_server_plain_upload_is_unchanged(async_client):
    """A pre-0.30 server answers 201 to every upload: no lookup, no 409."""
    client = _client(upload=None)
    client.upload_logo_file = AsyncMock(return_value=dict(EXISTING))
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post("/api/channels/logos/upload", files=_files())

    assert response.status_code == 200
    assert client.upload_logo_file.await_args.kwargs["overwrite"] is False
    client.find_logo_by_url.assert_not_awaited()
    client.fetch_logo_image.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["false", "", "0", "no"])
async def test_non_true_overwrite_values_do_not_overwrite(async_client, value):
    client = _client(upload=None)
    client.upload_logo_file = AsyncMock(return_value=dict(EXISTING))
    with patch("routers.channels.get_client", return_value=client):
        response = await async_client.post(
            "/api/channels/logos/upload", files=_files(), data={"overwrite": value}
        )

    assert response.status_code == 200
    assert client.upload_logo_file.await_args.kwargs["overwrite"] is False
