"""Request bodies of the M3U filter, profile and server-group writes (enhancedchannelmanager-2vqp5).

These six routes used to read the body with ``await request.json()`` inside
their catch-all, so a malformed body (or a JSON array where an object belongs)
escaped as a generic ``500 Internal server error``. They now take a typed
pass-through model: FastAPI answers 422 with the offending field before
Dispatcharr is called, and a valid body reaches the client exactly as sent,
unknown fields included, with nothing added for keys the caller left out
(PATCH semantics).
"""
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import pytest


@dataclass
class Route:
    name: str
    method: str
    path: str
    client_method: str
    # A body shaped like the frontend's own call (frontend/src/services/api.ts).
    valid_body: dict
    # A body with a known field of the wrong type, and that field's name.
    wrong_type_body: dict
    wrong_field: str
    # Positional args the client call gets before the body.
    client_args: tuple = ()


ROUTES = [
    Route("create_filter", "POST", "/api/m3u/accounts/1/filters", "create_m3u_filter",
          {"filter_type": "group", "regex_pattern": "^Sports", "exclude": False, "order": 2},
          {"filter_type": "group", "regex_pattern": "^Sports", "exclude": False, "order": "first"},
          "order", (1,)),
    Route("update_filter", "PUT", "/api/m3u/accounts/1/filters/2", "update_m3u_filter",
          {"filter_type": "name", "regex_pattern": "HD$", "exclude": True, "order": 0},
          {"regex_pattern": ["HD$"]},
          "regex_pattern", (1, 2)),
    Route("create_profile", "POST", "/api/m3u/accounts/1/profiles/", "create_m3u_profile",
          {"name": "Backup", "max_streams": 2, "is_active": True,
           "search_pattern": "^(.*)$", "replace_pattern": "$1"},
          {"name": "Backup", "max_streams": "lots"},
          "max_streams", (1,)),
    Route("update_profile", "PATCH", "/api/m3u/accounts/1/profiles/2/", "update_m3u_profile",
          {"name": "Primary"},
          {"is_active": {"on": True}},
          "is_active", (1, 2)),
    Route("create_server_group", "POST", "/api/m3u/server-groups", "create_server_group",
          {"name": "Sports"},
          {"name": {"en": "Sports"}},
          "name"),
    Route("update_server_group", "PATCH", "/api/m3u/server-groups/3", "update_server_group",
          {"name": "Sports Plus", "account_ids": [1, 2]},
          {"account_ids": "1,2"},
          "account_ids", (3,)),
]
IDS = [r.name for r in ROUTES]


def _client(route: Route) -> AsyncMock:
    client = AsyncMock()
    getattr(client, route.client_method).return_value = {"id": 3, "name": "ok"}
    client.get_server_groups.return_value = [{"id": 3, "name": "Sports", "account_ids": [1]}]
    return client


async def _send(async_client, route: Route, client: AsyncMock, **kwargs):
    with patch("routers.m3u.get_client", return_value=client), patch("routers.m3u.journal"):
        return await async_client.request(route.method, route.path, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_malformed_json_is_422_not_500(async_client, route):
    client = _client(route)

    response = await _send(
        async_client, route, client,
        content=b'{"name": "Sports",', headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert "json" in response.text.lower()
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
@pytest.mark.parametrize("body", [["name", "Sports"], "Sports", 7], ids=["array", "string", "number"])
async def test_non_object_body_is_422(async_client, route, body):
    client = _client(route)

    response = await _send(async_client, route, client, json=body)

    assert response.status_code == 422
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_wrong_field_type_is_422_naming_the_field(async_client, route):
    client = _client(route)

    response = await _send(async_client, route, client, json=route.wrong_type_body)

    assert response.status_code == 422
    locations = [err["loc"] for err in response.json()["detail"]]
    assert any(route.wrong_field in loc for loc in locations), locations
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_valid_body_reaches_dispatcharr_exactly_as_sent(async_client, route):
    client = _client(route)

    response = await _send(async_client, route, client, json=route.valid_body)

    assert response.status_code == 200
    getattr(client, route.client_method).assert_awaited_once_with(*route.client_args, route.valid_body)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_unknown_fields_pass_through_and_unset_fields_stay_out(async_client, route):
    """Fields ECM does not model still reach Dispatcharr; nothing is defaulted in."""
    client = _client(route)
    body = {"custom_properties": {"note": "kept"}, "future_field": 5}

    response = await _send(async_client, route, client, json=body)

    assert response.status_code == 200
    getattr(client, route.client_method).assert_awaited_once_with(*route.client_args, body)
