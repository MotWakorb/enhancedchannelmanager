"""Upstream Dispatcharr errors at the M3U router boundary (enhancedchannelmanager-ooli5).

Every M3U route that forwards to Dispatcharr maps an upstream 4xx through the
shared ``upstream_http_exception`` policy: a validation rejection reaches the
caller as 400 with the safe field -> message detail, a missing item as 404.
Upstream 5xx, connection failures and ECM-internal faults stay the generic
``500 Internal server error``. Raw upstream bodies, which can echo provider
URLs carrying Xtream Codes credentials, are never relayed or logged.

The routes already converted before this bead (account GET/PUT/PATCH/DELETE,
single refresh, stream metadata, guided auto-sync toggle) are pinned in
``test_m3u.py`` and ``test_m3u_group_auto_sync_toggle.py``; this file covers
the rest.
"""
import logging
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def _upstream_error(status: int, body: str, headers: dict | None = None) -> httpx.HTTPStatusError:
    """An ``httpx.HTTPStatusError`` shaped like ``response.raise_for_status()``."""
    request = httpx.Request("POST", "http://dispatcharr.test/api/m3u/accounts/")
    response = httpx.Response(status, request=request, text=body, headers=headers or {})
    return httpx.HTTPStatusError(
        f"Client error '{status}' for url '{request.url}'", request=request, response=response,
    )


@dataclass
class Route:
    """One M3U route and the client call whose failure it must map."""

    name: str
    method: str
    path: str
    client_method: str
    json: dict | None = None
    # Client reads the handler makes before the failing call.
    setup: dict = field(default_factory=dict)


ROUTES = [
    Route("create_account", "POST", "/api/m3u/accounts", "create_m3u_account",
          json={"name": "Provider A", "server_url": "http://prov.example/a.m3u"}),
    Route("refresh_all", "POST", "/api/m3u/refresh", "refresh_all_m3u_accounts"),
    Route("refresh_vod", "POST", "/api/m3u/accounts/1/refresh-vod", "refresh_m3u_vod"),
    Route("list_filters", "GET", "/api/m3u/accounts/1/filters", "get_m3u_filters"),
    Route("create_filter", "POST", "/api/m3u/accounts/1/filters", "create_m3u_filter",
          json={"regex_pattern": "("}),
    Route("update_filter", "PUT", "/api/m3u/accounts/1/filters/2", "update_m3u_filter",
          json={"regex_pattern": "("}),
    Route("delete_filter", "DELETE", "/api/m3u/accounts/1/filters/2", "delete_m3u_filter"),
    Route("list_profiles", "GET", "/api/m3u/accounts/1/profiles/", "get_m3u_profiles"),
    Route("create_profile", "POST", "/api/m3u/accounts/1/profiles/", "create_m3u_profile",
          json={"name": "Backup", "max_streams": -1}),
    Route("get_profile", "GET", "/api/m3u/accounts/1/profiles/2/", "get_m3u_profile"),
    Route("update_profile", "PATCH", "/api/m3u/accounts/1/profiles/2/", "update_m3u_profile",
          json={"max_streams": -1}),
    Route("delete_profile", "DELETE", "/api/m3u/accounts/1/profiles/2/", "delete_m3u_profile"),
    Route("group_settings", "PATCH", "/api/m3u/accounts/1/group-settings",
          "update_m3u_group_settings", json={"auto_channel_sync": True},
          setup={
              "get_m3u_account": {"id": 1, "name": "Provider A", "channel_groups": []},
              "get_channel_groups": [],
          }),
    Route("list_server_groups", "GET", "/api/m3u/server-groups", "get_server_groups"),
    Route("create_server_group", "POST", "/api/m3u/server-groups", "create_server_group",
          json={"name": "Sports", "account_ids": [1]}),
    Route("update_server_group", "PATCH", "/api/m3u/server-groups/3", "update_server_group",
          json={"name": "Sports"},
          setup={"get_server_groups": [{"id": 3, "name": "Sports", "account_ids": [1]}]}),
    Route("delete_server_group", "DELETE", "/api/m3u/server-groups/3", "delete_server_group",
          setup={"get_server_groups": [{"id": 3, "name": "Sports", "account_ids": [1]}]}),
]
IDS = [r.name for r in ROUTES]


async def _call(async_client, route: Route, error: Exception) -> httpx.Response:
    mock_client = AsyncMock()
    for method, value in route.setup.items():
        getattr(mock_client, method).return_value = value
    getattr(mock_client, route.client_method).side_effect = error
    with patch("routers.m3u.get_client", return_value=mock_client), \
         patch("routers.m3u.journal"):
        return await async_client.request(route.method, route.path, json=route.json)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_upstream_validation_400_reaches_caller(async_client, route):
    """A Dispatcharr DRF validation error is a 400 naming the field and message."""
    error = _upstream_error(400, '{"name": ["This field may not be blank."]}')

    response = await _call(async_client, route, error)

    assert response.status_code == 400
    assert response.json()["detail"] == "name: This field may not be blank."


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_upstream_conflict_maps_to_400_with_detail(async_client, route):
    """Other upstream 4xx collapse to 400 and keep the safe detail (shared policy)."""
    error = _upstream_error(409, '{"detail": "A server group with this name already exists."}')

    response = await _call(async_client, route, error)

    assert response.status_code == 400
    assert response.json()["detail"] == "A server group with this name already exists."


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_upstream_404_stays_404(async_client, route):
    """A missing upstream item is a 404, not a 500."""
    response = await _call(async_client, route, _upstream_error(404, '{"detail": "Not found."}'))

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found."


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
@pytest.mark.parametrize("error", [
    _upstream_error(500, "<html>Traceback: password=xcpass9926</html>"),
    _upstream_error(502, "Bad gateway"),
    httpx.ConnectError("connection refused"),
    RuntimeError("ECM-internal fault"),
], ids=["upstream-500", "upstream-502", "connect-error", "internal"])
async def test_server_faults_stay_generic_500(async_client, route, error):
    """Upstream 5xx, network and internal failures keep the generic 500."""
    response = await _call(async_client, route, error)

    assert response.status_code == 500
    assert response.json()["detail"] == "Internal server error"


# A Dispatcharr validation body that echoes the submitted provider URL. Every
# credential spelling here must be stripped: a full URL with userinfo and query
# credentials, a scheme-less get.php query, and an Xtream Codes stream path.
_CREDENTIAL_ECHO_BODY = (
    '{"server_url": ["Enter a valid URL: '
    'http://xcuser7781:xcpass9926@prov.example:8080/get.php?username=xcuser7781&password=xcpass9926"], '
    '"username": ["Provider rejected prov.example/get.php?username=xcuser7781&password=xcpass9926"], '
    '"password": ["Stream prov.example:8080/live/xcuser7781/xcpass9926/1.ts is unreachable."]}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_credential_bearing_upstream_body_is_not_echoed(async_client, route, caplog):
    """Credentials in an upstream body never reach the response or the log."""
    caplog.set_level(logging.DEBUG)

    response = await _call(async_client, route, _upstream_error(400, _CREDENTIAL_ECHO_BODY))

    assert response.status_code == 400
    detail = response.json()["detail"]
    # The field names survive, so the operator still learns what was rejected.
    assert "server_url:" in detail
    assert "Enter a valid URL" in detail
    for secret in ("xcpass9926", "xcuser7781"):
        assert secret not in response.text
        assert secret not in caplog.text


# Bodies recorded 2026-12-10 from a dev Dispatcharr through ECM's own client
# (each request rejected, nothing written): a blank server-group name, a blank
# M3U profile name, a missing server group, and the HTML page Dispatcharr
# answers when a filter is posted to an account that does not exist.
_ROUTES_BY_NAME = {r.name: r for r in ROUTES}
_RECORDED = [
    ("create_server_group", 400, '{"name":["This field may not be blank."]}',
     400, "name: This field may not be blank."),
    ("create_profile", 400, '{"name":["This field may not be blank."]}',
     400, "name: This field may not be blank."),
    ("delete_server_group", 404, '{"detail":"No ServerGroup matches the given query."}',
     404, "No ServerGroup matches the given query."),
    ("create_filter", 500,
     ('\n<!doctype html>\n<html lang="en">\n<head>\n  <title>Server Error (500)</title>\n</head>\n'
      '<body>\n  <h1>Server Error (500)</h1><p></p>\n</body>\n</html>\n'),
     500, "Internal server error"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route_name, upstream_status, body, expected_status, expected_detail",
    _RECORDED, ids=[r[0] for r in _RECORDED],
)
async def test_recorded_dispatcharr_responses(
    async_client, route_name, upstream_status, body, expected_status, expected_detail,
):
    """Real Dispatcharr error bodies map to the status and detail the caller sees."""
    route = _ROUTES_BY_NAME[route_name]

    response = await _call(async_client, route, _upstream_error(upstream_status, body))

    assert response.status_code == expected_status
    assert response.json()["detail"] == expected_detail


# enhancedchannelmanager-s2ti6: a Dispatcharr rate limit or a rejection of ECM's
# own Dispatcharr credentials is not the operator's input error, so neither
# collapses to 400 any more.


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_upstream_rate_limit_is_503_with_retry_after(async_client, route):
    """A Dispatcharr 429 is a retryable 503 carrying Dispatcharr's Retry-After."""
    error = _upstream_error(429, '{"detail": "Request was throttled."}', {"Retry-After": "20"})

    response = await _call(async_client, route, error)

    assert response.status_code == 503
    assert response.json()["detail"] == "Dispatcharr is rate-limiting requests; try again shortly."
    assert response.headers.get("retry-after") == "20"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
@pytest.mark.parametrize("status", [401, 403])
async def test_upstream_credential_rejection_is_502(async_client, route, status, caplog):
    """Dispatcharr refusing ECM's login is a 502 about the connection, not a 400."""
    caplog.set_level(logging.DEBUG)
    error = _upstream_error(status, '{"detail": "Invalid token tok-s2ti6-8e1f", "code": "token_not_valid"}')

    response = await _call(async_client, route, error)

    assert response.status_code == 502
    assert "Dispatcharr connection settings" in response.json()["detail"]
    assert "tok-s2ti6-8e1f" not in response.text
    assert "retry-after" not in response.headers
