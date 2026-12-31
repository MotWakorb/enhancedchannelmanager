"""bead enhancedchannelmanager-g5leo: the Guide's date choice reaches Dispatcharr.

Before this, ``GET /api/epg/grid`` accepted ``start``/``end`` and dropped them,
so every date but today showed nothing. Dispatcharr 0.31.0 accepts a window;
older releases ignore it and answer 200 with the default window, so ECM must
refuse rather than show the wrong day. The window is bounded to the Guide's
range so the widest request stays the size of one day.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import epg_grid_window
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from epg_grid_window import (
    GRID_WINDOW_MAX_SPAN,
    GridWindowError,
    format_grid_datetime,
    grid_window_support_for_version,
    resolve_grid_window,
)

FIXTURE = Path(__file__).parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _exchange(label):
    shapes = json.loads(FIXTURE.read_text(encoding="utf-8"))["shapes"]
    return shapes["epg_grid_window"]["exchanges"][label]


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    epg_grid_window.clear_version_cache()
    yield
    epg_grid_window.clear_version_cache()


def _client(version="0.35.1", grid=None):
    client = AsyncMock()
    client.settings = MagicMock(url="http://dispatcharr.test")
    client.get_version.return_value = {"version": version, "timestamp": None}
    client.get_epg_grid.return_value = grid if grid is not None else []
    return client


class TestResolveWindow:

    def test_no_parameters_means_no_window(self):
        assert resolve_grid_window(None, None, NOW) is None
        assert resolve_grid_window("", "", NOW) is None

    def test_start_and_end_are_parsed_to_utc(self):
        start, end = resolve_grid_window("2026-12-31T00:00:00-05:00", "2027-01-01T06:00:00-05:00", NOW)
        assert format_grid_datetime(start) == "2026-12-31T05:00:00Z"
        assert format_grid_datetime(end) == "2027-01-01T11:00:00Z"

    def test_a_naive_value_is_utc(self):
        start, _ = resolve_grid_window("2026-12-31T10:00:00", "2026-12-31T16:00:00", NOW)
        assert start == datetime(2026, 12, 31, 10, tzinfo=timezone.utc)

    def test_an_omitted_end_takes_dispatcharrs_default(self):
        start, end = resolve_grid_window("2026-12-31T10:00:00Z", None, NOW)
        assert end - start == timedelta(hours=24)

    @pytest.mark.parametrize("start,end,message", [
        ("not-a-date", None, "Invalid start"),
        ("2026-12-31T10:00:00Z", "later", "Invalid end"),
        ("2026-12-31T10:00:00Z", "2026-12-31T10:00:00Z", "after start"),
        ("2026-12-31T00:00:00Z", "2027-01-01T08:00:00Z", "31 hours"),
        ("2026-12-28T00:00:00Z", "2026-12-28T06:00:00Z", "3 days before"),
        ("2027-01-07T06:00:00Z", "2027-01-07T13:00:00Z", "7 days after"),
    ])
    def test_out_of_range_or_malformed_windows_are_refused(self, start, end, message):
        with pytest.raises(GridWindowError, match=message):
            resolve_grid_window(start, end, NOW)

    @pytest.mark.parametrize("offset_hours", [-14, -5, 0, 5.5, 12, 14])
    @pytest.mark.parametrize("day", [-2, -1, 0, 1, 5])
    def test_every_day_the_picker_offers_fits_in_every_time_zone(self, day, offset_hours):
        """The Guide asks for local midnight through 06:00 the next day."""
        tz = timezone(timedelta(hours=offset_hours))
        local_now = NOW.astimezone(tz)
        midnight = datetime(local_now.year, local_now.month, local_now.day, tzinfo=tz) + timedelta(days=day)
        window = resolve_grid_window(
            midnight.isoformat(), (midnight + timedelta(hours=30)).isoformat(), NOW,
        )
        assert window[1] - window[0] <= GRID_WINDOW_MAX_SPAN


class TestVersionGate:

    @pytest.mark.parametrize("version", ["0.31.0", "0.35.1", "v0.36.0", "1.0.0"])
    def test_supported_versions(self, version):
        assert grid_window_support_for_version(version).supported is True

    @pytest.mark.parametrize("version", ["0.28.2", "0.30.9"])
    def test_older_versions_say_why(self, version):
        support = grid_window_support_for_version(version)
        assert support.supported is False
        assert version in support.reason and "0.31.0" in support.reason

    @pytest.mark.parametrize("version", [None, "", "unknown", 7])
    def test_an_unread_version_is_not_assumed_new(self, version):
        support = grid_window_support_for_version(version)
        assert support.supported is False
        assert "could not read the Dispatcharr version" in support.reason


@pytest.mark.asyncio
class TestGridRoute:

    async def test_default_request_is_unchanged(self, async_client):
        """No window: no version read and no parameters for Dispatcharr."""
        client = _client(grid=[{"id": 1}])
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get("/api/epg/grid")
        assert response.status_code == 200
        assert response.json() == [{"id": 1}]
        client.get_epg_grid.assert_awaited_once_with()
        client.get_version.assert_not_awaited()

    async def test_a_window_is_sent_as_utc(self, async_client):
        client = _client()
        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        end = start + timedelta(hours=30)
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get(
                "/api/epg/grid",
                params={"start": start.isoformat(), "end": end.isoformat(), "channel_profile_id": 3},
            )
        assert response.status_code == 200, response.text
        client.get_epg_grid.assert_awaited_once_with(
            start=format_grid_datetime(start), end=format_grid_datetime(end), channel_profile_id=3,
        )

    async def test_profile_alone_is_sent(self, async_client):
        client = _client()
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get("/api/epg/grid", params={"channel_profile_id": 2})
        assert response.status_code == 200
        client.get_epg_grid.assert_awaited_once_with(start=None, end=None, channel_profile_id=2)

    @pytest.mark.parametrize("version", ["0.28.2", None])
    async def test_older_dispatcharr_is_refused_not_silently_defaulted(self, async_client, version):
        client = _client(version=version)
        start = datetime.now(timezone.utc) + timedelta(days=1)
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get(
                "/api/epg/grid",
                params={"start": start.isoformat(), "end": (start + timedelta(hours=6)).isoformat()},
            )
        assert response.status_code == 409
        assert "0.31.0" in response.json()["detail"]
        client.get_epg_grid.assert_not_awaited()

    async def test_out_of_range_window_never_reaches_dispatcharr(self, async_client):
        client = _client()
        start = datetime.now(timezone.utc) + timedelta(days=10)
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get(
                "/api/epg/grid",
                params={"start": start.isoformat(), "end": (start + timedelta(hours=6)).isoformat()},
            )
        assert response.status_code == 400
        assert "7 days after" in response.json()["detail"]
        client.get_epg_grid.assert_not_awaited()

    async def test_bad_profile_id_is_rejected(self, async_client):
        client = _client()
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get("/api/epg/grid", params={"channel_profile_id": 0})
        assert response.status_code == 422
        client.get_epg_grid.assert_not_awaited()

    async def test_window_support_route(self, async_client):
        with patch("routers.epg.get_client", return_value=_client(version="0.28.2")):
            response = await async_client.get("/api/epg/grid/window-support")
        assert response.status_code == 200
        body = response.json()
        assert body["supported"] is False
        assert "0.28.2" in body["reason"]
        assert body["min_dispatcharr_version"] == "0.31.0"
        assert (body["max_past_hours"], body["max_future_hours"], body["max_span_hours"]) == (72, 168, 31)

    async def test_a_version_read_is_cached_but_a_failure_is_not(self, async_client):
        client = _client()
        client.get_version.side_effect = [RuntimeError("down"), {"version": "0.35.1"}]
        with patch("routers.epg.get_client", return_value=client):
            first = (await async_client.get("/api/epg/grid/window-support")).json()
            second = (await async_client.get("/api/epg/grid/window-support")).json()
            third = (await async_client.get("/api/epg/grid/window-support")).json()
        assert (first["supported"], second["supported"], third["supported"]) == (False, True, True)
        assert client.get_version.await_count == 2


@pytest.mark.asyncio
class TestClientSendsTheWindow:

    async def _client_with_recorded(self, label):
        response = MagicMock()
        response.json.return_value = _exchange(label)["body"]
        response.raise_for_status.return_value = None
        client = DispatcharrClient(DispatcharrSettings(url="http://dispatcharr.test"))
        client._request = AsyncMock(return_value=response)
        return client

    async def test_default_sends_no_parameters(self):
        client = await self._client_with_recorded("epg_grid_default")
        try:
            programs = await client.get_epg_grid()
        finally:
            await client.close()
        client._request.assert_awaited_once_with("GET", "/api/epg/grid/")
        assert programs == _exchange("epg_grid_default")["body"]["data"]

    async def test_window_and_profile_are_query_parameters(self):
        recorded = _exchange("epg_grid_start_end")
        client = await self._client_with_recorded("epg_grid_start_end")
        try:
            programs = await client.get_epg_grid(
                start=recorded["query"]["start"], end=recorded["query"]["end"], channel_profile_id=4,
            )
        finally:
            await client.close()
        client._request.assert_awaited_once_with(
            "GET", "/api/epg/grid/",
            params={"start": recorded["query"]["start"], "end": recorded["query"]["end"], "channel_profile_id": 4},
        )
        # Dispatcharr 0.35.1 served exactly the asked-for day.
        assert programs and all(p["start_time"].startswith("2027-01-02") for p in programs)


# ---------------------------------------------------------------------------
# MCP: get_epg_grid sends the window through the allow-listed GET /api/epg/grid
# in every auth posture. The window-support read is the Guide's, not a tool's,
# so the sidecar is refused it like any route off the allow-list.
# ---------------------------------------------------------------------------

from types import SimpleNamespace
from urllib.parse import urlencode

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


@pytest.fixture
def sidecar(tmp_path):
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key="synthetic-inbound-client-key-g5leo")

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__("settings", AuthSettings(**POSTURES[name])),
        )


def _sidecar_headers(credentials, target):
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, "GET", target, None),
    }


def test_the_grid_stays_on_the_allow_list_and_window_support_is_not():
    assert ("GET", "/api/epg/grid") in MCP_ALLOWED_ROUTES
    assert ("GET", "/api/epg/grid/window-support") not in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestSidecarWindowInEveryPosture:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_window_and_profile_reach_dispatcharr(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        end = start + timedelta(hours=12)
        query = urlencode({
            "start": format_grid_datetime(start), "end": format_grid_datetime(end), "channel_profile_id": 2,
        })
        target = f"/api/epg/grid?{query}"
        client = _client()
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get(target, headers=_sidecar_headers(sidecar.credentials, target))
        assert response.status_code == 200, response.text
        client.get_epg_grid.assert_awaited_once_with(
            start=format_grid_datetime(start), end=format_grid_datetime(end), channel_profile_id=2,
        )

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_window_support_is_refused_to_the_sidecar(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        target = "/api/epg/grid/window-support"
        client = _client()
        with patch("routers.epg.get_client", return_value=client):
            response = await async_client.get(target, headers=_sidecar_headers(sidecar.credentials, target))
        assert response.status_code == 403
        client.get_version.assert_not_awaited()
