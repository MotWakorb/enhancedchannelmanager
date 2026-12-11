"""Request bodies of the M3U account and group-settings writes (enhancedchannelmanager-j0be1).

The account create, PUT and PATCH routes and the group-settings PATCH read
their body with ``await request.json()`` inside their catch-all, so a
malformed body, a non-object body, or a known field of the wrong type escaped
as a generic ``500 Internal server error`` (or, for a wrong type, was sent on
to Dispatcharr). They now take typed pass-through models, as the filter,
profile and server-group routes do (enhancedchannelmanager-2vqp5): FastAPI
answers 422 naming the field before Dispatcharr is called, and a valid body
reaches the client exactly as before, unknown fields included, with nothing
added for keys the caller left out.

The "exact shape" cases are the payloads the real callers build:
``frontend/src/components/M3UAccountModal.tsx`` (create and PUT),
``frontend/src/components/tabs/M3UManagerTab.tsx`` (PATCH toggle and Sync
Groups), ``frontend/src/components/M3UGroupsModal.tsx`` (group-settings save
and linked-account save) and ``mcp-server/tools/m3u.py``
(``create_m3u_account``, ``update_m3u_account`` and the two group-settings
tools). They are compared as canonical JSON, so an int that became a float
(or any other coercion) fails, not only a missing key.
"""
import copy
import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import pytest

from services.m3u_group_state import merge_group_settings_row


# A group row as Dispatcharr stores it (types surveyed from a live instance:
# auto_sync_channel_start is a float, custom_properties an object).
CURRENT_ROW = {
    "id": 77,
    "channel_group": 1304,
    "enabled": True,
    "auto_channel_sync": True,
    "auto_sync_channel_start": 101.0,
    "auto_sync_channel_end": None,
    "custom_properties": {"channel_numbering_mode": "assigned"},
    "is_stale": False,
    "last_seen": "2026-07-16T23:34:02.303249Z",
    "stream_count": 56,
}


def _account() -> dict:
    return {
        "id": 1,
        "name": "Sling TV",
        "is_active": True,
        "channel_groups": [copy.deepcopy(CURRENT_ROW)],
    }


def _client() -> AsyncMock:
    client = AsyncMock()
    client.get_m3u_account.return_value = _account()
    client.create_m3u_account.return_value = {"id": 1, "name": "Sling TV"}
    client.update_m3u_account.return_value = {"id": 1, "name": "Sling TV"}
    client.patch_m3u_account.return_value = {"id": 1, "name": "Sling TV"}
    client.get_channel_groups.return_value = [{"id": 1304, "name": "Sports"}]
    client.get_all_m3u_group_settings.return_value = {}
    client.update_m3u_group_settings.return_value = {"message": "ok"}
    return client


async def _no_live_rules():
    return set()


@dataclass
class Route:
    name: str
    method: str
    path: str
    client_method: str
    wrong_type_body: dict
    wrong_field: str
    client_args: tuple = ()


ROUTES = [
    Route("create_account", "POST", "/api/m3u/accounts", "create_m3u_account",
          {"name": "Sling TV", "account_type": "XC", "max_streams": "lots"}, "max_streams"),
    Route("update_account", "PUT", "/api/m3u/accounts/1", "update_m3u_account",
          {"name": "Sling TV", "server_url": 123}, "server_url", (1,)),
    Route("patch_account", "PATCH", "/api/m3u/accounts/1", "patch_m3u_account",
          {"is_active": {"on": True}}, "is_active", (1,)),
    Route("group_settings", "PATCH", "/api/m3u/accounts/1/group-settings",
          "update_m3u_group_settings", {"group_settings": "all"}, "group_settings", (1,)),
]
IDS = [r.name for r in ROUTES]


async def _send(async_client, method, path, client, **kwargs):
    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal"), \
         patch("services.profile_reconcile._resolve_live_rule_ids", _no_live_rules):
        return await async_client.request(method, path, **kwargs)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True)


# ---------------------------------------------------------------------------
# Malformed input answers 422, and nothing reaches Dispatcharr
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_malformed_json_is_422_not_500(async_client, route):
    client = _client()

    response = await _send(
        async_client, route.method, route.path, client,
        content=b'{"name": "Sling TV",', headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert "json" in response.text.lower()
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
@pytest.mark.parametrize("body", [["name", "Sling TV"], "Sling TV", 7], ids=["array", "string", "number"])
async def test_non_object_body_is_422(async_client, route, body):
    client = _client()

    response = await _send(async_client, route.method, route.path, client, json=body)

    assert response.status_code == 422
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES, ids=IDS)
async def test_wrong_field_type_is_422_naming_the_field(async_client, route):
    client = _client()

    response = await _send(async_client, route.method, route.path, client, json=route.wrong_type_body)

    assert response.status_code == 422
    locations = [err["loc"] for err in response.json()["detail"]]
    assert any(route.wrong_field in loc for loc in locations), locations
    getattr(client, route.client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows,field",
    [
        ([5], None),                                       # a row that is not an object
        ([{"channel_group": "Sports", "enabled": True}], "channel_group"),
        ([{"channel_group": 1304, "enabled": "maybe"}], "enabled"),
        ([{"channel_group": 1304, "custom_properties": ["x"]}], "custom_properties"),
        ([{"channel_group": 1304, "auto_sync_channel_start": "first"}], "auto_sync_channel_start"),
    ],
    ids=["non_object_row", "channel_group", "enabled", "custom_properties", "start"],
)
async def test_bad_group_settings_row_is_422(async_client, rows, field):
    client = _client()

    response = await _send(
        async_client, "PATCH", "/api/m3u/accounts/1/group-settings", client,
        json={"group_settings": rows},
    )

    assert response.status_code == 422
    locations = [err["loc"] for err in response.json()["detail"]]
    assert all("group_settings" in loc for loc in locations), locations
    if field is not None:
        assert any(field in loc for loc in locations), locations
    client.update_m3u_group_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_integer_profile_ids_keep_their_own_422(async_client):
    """The route's own channel_profile_ids check still answers, unchanged."""
    client = _client()

    response = await _send(
        async_client, "PATCH", "/api/m3u/accounts/1/group-settings", client,
        json={"group_settings": [
            {"channel_group": 1304, "custom_properties": {"channel_profile_ids": ["abc"]}},
        ]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "channel_profile_ids must be integers; got 'abc'"
    client.update_m3u_group_settings.assert_not_awaited()


# ---------------------------------------------------------------------------
# The real callers' payloads pass through unchanged
# ---------------------------------------------------------------------------

# M3UAccountModal.tsx, XtreamCodes account, credentials changed.
MODAL_XC_BODY = {
    "name": "Sling TV",
    "account_type": "XC",
    "server_url": "http://provider.example:8080",
    "file_path": None,
    "server_group": None,
    "max_streams": 2,
    "refresh_interval": 24,
    "stale_stream_days": 7,
    "enable_vod": False,
    "auto_enable_new_groups_live": True,
    "auto_enable_new_groups_vod": False,
    "auto_enable_new_groups_series": False,
    "is_active": True,
    "username": "user",
    "password": "secret",
}

# M3UAccountModal.tsx, standard account from an uploaded file, server group set.
MODAL_STD_FILE_BODY = {
    "name": "Local list",
    "account_type": "STD",
    "server_url": None,
    "file_path": "/config/m3u_uploads/ab12cd34_list.m3u",
    "server_group": 3,
    "max_streams": 0,
    "refresh_interval": 0,
    "stale_stream_days": 7,
    "enable_vod": False,
    "auto_enable_new_groups_live": True,
    "auto_enable_new_groups_vod": True,
    "auto_enable_new_groups_series": True,
    "is_active": True,
}

# mcp-server/tools/m3u.py create_m3u_account, every optional argument given.
MCP_CREATE_BODY = {
    "name": "Pluto",
    "url": "http://pluto.example/list.m3u",
    "account_type": "STD",
    "file_path": "/config/m3u_uploads/x.m3u",
    "server_group": 2,
    "max_streams": 4,
    "is_active": False,
    "refresh_interval": 12,
    "stale_stream_days": 3,
    "enable_vod": True,
    "auto_enable_new_groups_live": False,
    "auto_enable_new_groups_vod": True,
    "auto_enable_new_groups_series": False,
    "username": "u",
    "password": "p",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [MODAL_XC_BODY, MODAL_STD_FILE_BODY], ids=["modal_xc", "modal_std_file"])
async def test_create_forwards_the_modal_body_exactly(async_client, body):
    client = _client()

    response = await _send(async_client, "POST", "/api/m3u/accounts", client, json=body)

    assert response.status_code == 200
    sent = client.create_m3u_account.await_args.args[0]
    assert _canonical(sent) == _canonical(body)


@pytest.mark.asyncio
async def test_create_from_mcp_still_promotes_url_to_server_url(async_client):
    client = _client()

    response = await _send(async_client, "POST", "/api/m3u/accounts", client, json=MCP_CREATE_BODY)

    assert response.status_code == 200
    expected = {k: v for k, v in MCP_CREATE_BODY.items() if k != "url"}
    expected["server_url"] = MCP_CREATE_BODY["url"]
    sent = client.create_m3u_account.await_args.args[0]
    assert _canonical(sent) == _canonical(expected)


@pytest.mark.asyncio
async def test_create_bad_url_scheme_is_still_400(async_client):
    client = _client()

    response = await _send(
        async_client, "POST", "/api/m3u/accounts", client,
        json={"name": "Bad", "account_type": "STD", "server_url": "file:///etc/passwd"},
    )

    assert response.status_code == 400
    client.create_m3u_account.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [MODAL_XC_BODY, MODAL_STD_FILE_BODY], ids=["modal_xc", "modal_std_file"])
async def test_put_forwards_the_modal_body_exactly(async_client, body):
    client = _client()

    response = await _send(async_client, "PUT", "/api/m3u/accounts/1", client, json=body)

    assert response.status_code == 200
    args = client.update_m3u_account.await_args.args
    assert args[0] == 1
    assert _canonical(args[1]) == _canonical(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"is_active": False},                                    # M3UManagerTab toggle
        {"name": "Sling TV 2", "url": "http://x.example/l.m3u", "is_active": True},  # MCP update_m3u_account
        {"server_url": "https://x.example/l.m3u"},
    ],
    ids=["toggle", "mcp_update", "server_url"],
)
async def test_patch_forwards_the_body_exactly(async_client, body):
    client = _client()

    response = await _send(async_client, "PATCH", "/api/m3u/accounts/1", client, json=body)

    assert response.status_code == 200
    args = client.patch_m3u_account.await_args.args
    assert args[0] == 1
    assert _canonical(args[1]) == _canonical(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,client_method,args",
    [
        ("POST", "/api/m3u/accounts", "create_m3u_account", ()),
        ("PUT", "/api/m3u/accounts/1", "update_m3u_account", (1,)),
        ("PATCH", "/api/m3u/accounts/1", "patch_m3u_account", (1,)),
    ],
    ids=["create", "put", "patch"],
)
async def test_account_unknown_fields_pass_through_and_unset_fields_stay_out(
    async_client, method, path, client_method, args,
):
    client = _client()
    body = {"cron_expression": "0 4 * * *", "custom_properties": {"note": "kept"}, "future_field": 5}

    response = await _send(async_client, method, path, client, json=body)

    assert response.status_code == 200
    sent = getattr(client, client_method).await_args.args
    assert sent[: len(args)] == args
    assert _canonical(sent[len(args)]) == _canonical(body)


# M3UGroupsModal.tsx primary save: full rows with id.
MODAL_ROWS = [{
    "id": 77,
    "channel_group": 1304,
    "enabled": False,
    "auto_channel_sync": True,
    "auto_sync_channel_start": 101.0,
    "auto_sync_channel_end": None,
    "custom_properties": {"channel_numbering_mode": "assigned"},
}]
# M3UGroupsModal.tsx linked-account save: full rows, no id.
LINKED_ROWS = [{
    "channel_group": 1304,
    "enabled": True,
    "auto_channel_sync": True,
    "auto_sync_channel_start": 101.0,
    "auto_sync_channel_end": None,
    "custom_properties": {"channel_numbering_mode": "assigned"},
}]
# M3UManagerTab.tsx Sync Groups: partial rows (the route completes them).
SYNC_ROWS = [{
    "channel_group": 1304,
    "enabled": True,
    "auto_channel_sync": True,
    "auto_sync_channel_start": 101,
}]
# mcp-server/tools/m3u.py _full_group_row(current, enabled=...): the stored
# row's upsert fields, verbatim, with `enabled` overlaid.
MCP_ROWS = [{
    "id": 77,
    "enabled": False,
    "auto_channel_sync": True,
    "auto_sync_channel_start": 101.0,
    "auto_sync_channel_end": None,
    "custom_properties": {"channel_numbering_mode": "assigned"},
    "channel_group": 1304,
}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows", [MODAL_ROWS, LINKED_ROWS, SYNC_ROWS, MCP_ROWS],
    ids=["groups_modal", "linked_account", "sync_groups", "mcp_tool"],
)
async def test_group_settings_forward_the_caller_rows_exactly(async_client, rows):
    client = _client()

    response = await _send(
        async_client, "PATCH", "/api/m3u/accounts/1/group-settings", client,
        json={"group_settings": rows},
    )

    assert response.status_code == 200
    args = client.update_m3u_group_settings.await_args.args
    assert args[0] == 1
    # What the route has always forwarded: each row completed from the
    # group's stored state (bead igqcy), nothing else changed.
    expected = {"group_settings": [merge_group_settings_row(CURRENT_ROW, r) for r in rows]}
    assert _canonical(args[1]) == _canonical(expected)


@pytest.mark.asyncio
async def test_group_settings_unknown_fields_pass_through(async_client):
    client = _client()
    row = {
        "channel_group": 1304, "enabled": True, "auto_channel_sync": True,
        "auto_sync_channel_start": 101.0, "auto_sync_channel_end": None,
        "custom_properties": {"channel_numbering_mode": "assigned"},
        "future_row_field": "kept",
    }
    body = {"group_settings": [row], "future_top_field": 1}

    response = await _send(
        async_client, "PATCH", "/api/m3u/accounts/1/group-settings", client, json=body,
    )

    assert response.status_code == 200
    expected = {
        "group_settings": [merge_group_settings_row(CURRENT_ROW, row)],
        "future_top_field": 1,
    }
    assert _canonical(client.update_m3u_group_settings.await_args.args[1]) == _canonical(expected)
