"""Dummy EPG routes answer with fixed details, never ``str(e)``
(enhancedchannelmanager-gkq8x).

Every handler in ``routers/dummy_epg.py`` used to raise
``HTTPException(500, detail=str(e))``. The app-level handler turns a 500 into
"Internal server error" for HTTP clients, but the detail is still consumed in
process, and a 4xx is not masked at all. The XMLTV routes fetch channels from
Dispatcharr, so their exception is httpx text naming the internal Dispatcharr
URL. Each route now raises a fixed per-route detail and logs the exception
through ``redact_log_diagnostic``. Two operator-caused local failures keep
their text, scrubbed: invalid import YAML, and an unknown preview timezone.

The routers' own detail is read from an app without the 500-masking handler.
Synthetic sentinels only; none is registered with the process scrubber.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient

XC_USER = "synthetic-xc-user-gkq8x-2f61"
XC_PASS = "synthetic-xc-pass-gkq8x-7d09"
PROVIDER_HOST = "synthetic-provider-gkq8x.invalid"
XC_PLAYLIST_URL = (
    f"http://{PROVIDER_HOST}:8080/get.php?username={XC_USER}&password={XC_PASS}&type=m3u_plus"
)
INTERNAL_HOST = "dispatcharr-gkq8x.internal"
INTERNAL_URL = f"http://{INTERNAL_HOST}:9191"
API_KEY = "test-only-gkq8x-api-key-1b7e0c55aa"
SECRETS = (XC_USER, XC_PASS, PROVIDER_HOST, INTERNAL_HOST)
LEAK = RuntimeError(f"backend said {XC_PLAYLIST_URL} via {INTERNAL_URL}")


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into: {text[:400]!r}"


async def _get_channels_500() -> Exception:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="<html>boom</html>")

    client = DispatcharrClient(
        DispatcharrSettings(url=INTERNAL_URL, auth_method="api_key", api_key=API_KEY)
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await client.get_channels(page=1, page_size=500)
    except Exception as exc:  # noqa: BLE001 - the exception is the fixture
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError("get_channels did not raise")


@pytest.fixture
async def bare_client(async_client):
    """The dummy EPG router on an app without the 500-masking handler."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from main import app as main_app
    from routers.dummy_epg import router

    bare = FastAPI()
    bare.include_router(router)
    bare.dependency_overrides = dict(main_app.dependency_overrides)
    async with AsyncClient(transport=ASGITransport(app=bare), base_url="http://test") as client:
        yield client


@pytest.fixture
def profile_id(test_session) -> int:
    from models import DummyEPGProfile

    profile = DummyEPGProfile(name="gkq8x profile", enabled=True)
    test_session.add(profile)
    test_session.commit()
    return profile.id


def _logged(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


PREVIEW = {"sample_name": "Test", "event_timezone": "UTC", "program_duration": 180}

# (method, path template, json body, expected detail). ``{id}`` is the seeded
# profile. Each fails through the session's ``query``.
QUERY_ROUTES = [
    ("get", "/api/dummy-epg/profiles", None, "Failed to list dummy EPG profiles."),
    ("post", "/api/dummy-epg/profiles", {"name": "new"}, "Failed to create the dummy EPG profile."),
    ("get", "/api/dummy-epg/profiles/{id}", None, "Failed to read dummy EPG profile {id}."),
    ("patch", "/api/dummy-epg/profiles/{id}", {"name": "x"}, "Failed to update dummy EPG profile {id}."),
    ("delete", "/api/dummy-epg/profiles/{id}", None, "Failed to delete dummy EPG profile {id}."),
    ("get", "/api/dummy-epg/lint-findings", None, "Failed to read dummy EPG lint findings."),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), QUERY_ROUTES,
                         ids=[f"{m} {p}" for m, p, _, _ in QUERY_ROUTES])
async def test_profile_route_500_has_a_fixed_detail(
    bare_client, test_session, profile_id, caplog, method, path, body, expected,
):
    kwargs = {"json": body} if body is not None else {}
    with patch.object(test_session, "query", side_effect=LEAK), caplog.at_level("WARNING"):
        response = await bare_client.request(method.upper(), path.format(id=profile_id), **kwargs)

    assert response.status_code == 500
    assert response.json()["detail"] == expected.format(id=profile_id)
    logged = _logged(caplog)
    assert "backend said" in logged  # the operator keeps the diagnostic
    _assert_clean(logged)


XMLTV_ROUTES = [
    ("get", "/api/dummy-epg/xmltv", "Failed to generate the dummy EPG XMLTV."),
    ("get", "/api/dummy-epg/xmltv/{id}", "Failed to generate the dummy EPG XMLTV for profile {id}."),
    ("post", "/api/dummy-epg/generate", "Failed to regenerate the dummy EPG XMLTV."),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "expected"), XMLTV_ROUTES,
                         ids=[p for _, p, _ in XMLTV_ROUTES])
async def test_xmltv_route_500_keeps_the_internal_url_out(
    bare_client, profile_id, caplog, method, path, expected,
):
    error = await _get_channels_500()
    assert INTERNAL_HOST in str(error)
    with patch("routers.dummy_epg.cache.get", return_value=None), patch(
        "routers.dummy_epg._fetch_all_channels", AsyncMock(side_effect=error),
    ), caplog.at_level("WARNING"):
        response = await bare_client.request(method.upper(), path.format(id=profile_id))

    assert response.status_code == 500
    assert response.json()["detail"] == expected.format(id=profile_id)
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "expected"),
    [
        ("/api/dummy-epg/preview", PREVIEW, "Dummy EPG preview failed."),
        (
            "/api/dummy-epg/preview/batch",
            {**{k: v for k, v in PREVIEW.items() if k != "sample_name"}, "sample_names": ["Test"]},
            "Dummy EPG batch preview failed.",
        ),
    ],
    ids=["preview", "batch"],
)
async def test_preview_500_has_a_fixed_detail(bare_client, caplog, path, body, expected):
    with patch("routers.dummy_epg.run_cpu_bound", AsyncMock(side_effect=LEAK)), \
            caplog.at_level("WARNING"):
        response = await bare_client.post(path, json=body)

    assert response.status_code == 500
    assert response.json()["detail"] == expected
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
async def test_preview_unknown_timezone_is_a_400_naming_the_zone(bare_client):
    response = await bare_client.post("/api/dummy-epg/preview", json={
        "sample_name": "Lakers vs Celtics 7:30 PM",
        "title_pattern": r"(?P<title>.+?) (?P<hour>\d+):(?P<minute>\d+) (?P<ampm>AM|PM)",
        "time_pattern": r"(?P<hour>\d+):(?P<minute>\d+) (?P<ampm>AM|PM)",
        "event_timezone": "Mars/Olympus_Mons",
        "program_duration": 180,
    })

    assert response.status_code == 400
    assert response.json()["detail"] == "Unknown timezone: 'Mars/Olympus_Mons'"


@pytest.mark.asyncio
async def test_import_500_has_a_fixed_detail(bare_client, caplog):
    yaml_content = "profiles:\n  - name: imported\n"
    with patch("routers.dummy_epg.get_client") as get_client, patch(
        "routers.dummy_epg._apply_profile_fields", side_effect=LEAK,
    ), caplog.at_level("WARNING"):
        get_client.return_value.get_channel_groups = AsyncMock(return_value=[])
        response = await bare_client.post(
            "/api/dummy-epg/profiles/import/yaml", json={"yaml_content": yaml_content},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to import dummy EPG profiles."
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
async def test_invalid_import_yaml_keeps_its_text_scrubbed(bare_client):
    # Short enough that the parser's quoted snippet holds the whole line.
    yaml_content = "a: b\n  c: http://gkuser:gkpw8x@h.invalid/get.php?password=gkpw8x\n"

    response = await bare_client.post(
        "/api/dummy-epg/profiles/import/yaml", json={"yaml_content": yaml_content},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Invalid YAML: mapping values are not allowed here")
    assert "line 2, column 4" in detail  # the parser's position survives
    assert "gkpw8x" not in detail
    assert "gkuser" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("yaml_content", "expected", "secrets"),
    [
        # PyYAML cuts its snippet with " ... ", which splits the URL so the
        # URL rules no longer see a whole path (enhancedchannelmanager-f88y3.5,
        # the shapes the f88y3.2 review found for the pipeline import).
        (
            'profiles:\n - name: x\n   : "http://h.invalid/U/PWsecretE/12345.ts',
            "Invalid YAML: expected <block end>, but found ':' (line 3, column 4)",
            ("PWs", "/U/", "h.invalid"),
        ),
        (
            'profiles:\n - name: x\n   : "http://h.invalid:8080/live/XCuserE5/XCpassE5/12345.ts',
            None,
            ("XCu", "XCp", "h.invalid"),
        ),
    ],
    ids=["xc-shape", "xc-live"],
)
async def test_invalid_import_yaml_detail_carries_no_snippet(
    bare_client, yaml_content, expected, secrets,
):
    response = await bare_client.post(
        "/api/dummy-epg/profiles/import/yaml", json={"yaml_content": yaml_content},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert re.fullmatch(r"Invalid YAML: [^\n]+ \(line \d+, column \d+\)", detail), detail
    if expected is not None:
        assert detail == expected
    for secret in secrets:
        assert secret not in detail, f"{secret!r} leaked: {detail!r}"


def test_no_dummy_epg_route_returns_exception_text():
    source = (Path(__file__).resolve().parents[2] / "routers" / "dummy_epg.py").read_text()
    assert "detail=str(" not in source
    assert 'detail=f"Invalid YAML: {e}"' not in source


@pytest.mark.asyncio
async def test_full_app_still_answers_with_its_generic_500(async_client, test_session):
    with patch.object(test_session, "query", side_effect=LEAK):
        response = await async_client.get("/api/dummy-epg/profiles")
    assert response.status_code == 500
    assert response.json()["detail"] == "Internal server error"
