"""``DispatcharrClient.upload_logo_file`` on Dispatcharr 0.30+ (bead
enhancedchannelmanager-c69c5).

Since Dispatcharr 0.30, ``POST /api/channels/logos/upload/`` answers 409 with
``{"error": "A logo named '<file>' already exists.", "already_exists": true}``
when ``/data/logos/<file>`` is already on disk, unless the form carries
``overwrite=true`` (v0.35.1 ``apps/channels/api_views.py`` 3410-3417, parsed by
``_parse_request_bool``: "1", "true", "yes", "on"). Older servers have no such
check: they ignore the field and overwrite the file silently.

The client therefore:

* sends ``overwrite=true`` only when the caller asks for it, so the request a
  default caller sends is byte-for-byte what it sent before;
* raises :class:`LogoFileExistsError` (carrying the file name) on a 409, so each
  caller can choose to reuse, rename or confirm a replacement, instead of a
  generic exception carrying the upstream body.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient, LogoFileExistsError

UPSTREAM_409_BODY = {
    "error": "A logo named 'espn.png' already exists.",
    "already_exists": True,
}


def _response(status_code: int, json_body=None, text: str = ""):
    resp = AsyncMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json = lambda: json_body if json_body is not None else {}
    resp.text = text
    return resp


def _make_client():
    settings = DispatcharrSettings(
        url="http://dispatcharr:8000",
        auth_method="password",
        username="test-only-logo-upload-user-41c8",
        password="test-only-logo-upload-pass-9e2f",
    )
    return DispatcharrClient(settings)


@pytest.mark.asyncio
async def test_default_upload_sends_no_overwrite_field():
    client = _make_client()
    created = {"id": 12, "name": "espn", "url": "/data/logos/espn.png"}
    with patch.object(
        client, "_request", AsyncMock(return_value=_response(201, created))
    ) as req:
        result = await client.upload_logo_file("espn", "espn.png", b"\x89PNG", "image/png")

    assert result == created
    kwargs = req.await_args.kwargs
    assert kwargs["data"] == {"name": "espn"}
    assert kwargs["files"]["file"][0] == "espn.png"


@pytest.mark.asyncio
async def test_overwrite_sends_the_value_upstream_parses_as_true():
    client = _make_client()
    created = {"id": 12, "name": "espn", "url": "/data/logos/espn.png"}
    with patch.object(
        client, "_request", AsyncMock(return_value=_response(201, created))
    ) as req:
        await client.upload_logo_file(
            "espn", "espn.png", b"\x89PNG", "image/png", overwrite=True
        )

    sent = req.await_args.kwargs["data"]
    assert sent["name"] == "espn"
    # Upstream's _parse_request_bool accepts "1", "true", "yes", "on".
    assert sent["overwrite"] in ("1", "true", "yes", "on")


@pytest.mark.asyncio
async def test_409_raises_logo_file_exists_with_the_filename():
    client = _make_client()
    with patch.object(
        client, "_request",
        AsyncMock(return_value=_response(409, UPSTREAM_409_BODY, text="ignored")),
    ):
        with pytest.raises(LogoFileExistsError) as excinfo:
            await client.upload_logo_file("espn", "espn.png", b"\x89PNG", "image/png")

    assert excinfo.value.filename == "espn.png"
    # The upstream body is not carried into the exception text.
    assert "already_exists" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_old_server_ignores_overwrite_and_returns_the_row():
    """Pre-0.30 servers never answer 409: a replace upload just succeeds, and
    sending the unknown field changes nothing about the outcome."""
    client = _make_client()
    row = {"id": 5, "name": "espn", "url": "/data/logos/espn.png"}
    with patch.object(client, "_request", AsyncMock(return_value=_response(201, row))):
        assert await client.upload_logo_file(
            "espn", "espn.png", b"\x89PNG", "image/png", overwrite=True
        ) == row
        assert await client.upload_logo_file(
            "espn", "espn.png", b"\x89PNG", "image/png"
        ) == row


@pytest.mark.asyncio
async def test_other_errors_are_not_reported_as_an_existing_file():
    client = _make_client()
    with patch.object(
        client, "_request",
        AsyncMock(return_value=_response(400, {"error": "Unsupported file type"})),
    ):
        with pytest.raises(Exception) as excinfo:
            await client.upload_logo_file("espn", "espn.png", b"\x89PNG", "image/png")
    assert not isinstance(excinfo.value, LogoFileExistsError)
