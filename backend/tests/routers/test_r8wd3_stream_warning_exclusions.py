"""bead enhancedchannelmanager-r8wd3: groups the channels-without-streams warning skips.

The list is ``{id, name}`` pairs in settings. An entry applies only while the
id and the name still agree; otherwise it is re-bound by name, or dropped with
a notice, and never applied to whatever group now holds the id. These tests
pin that, the routes (admin-only writes, MCP read and edit in every auth
posture), the rename made through ECM, and that backups carry the list.
"""
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import config
import stream_warning_exclusions as exclusions
from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import User

PATH = "/api/channel-groups/stream-warning-exclusions"

LIVE = [
    {"id": 12, "name": "Synth Events"},
    {"id": 13, "name": "Synth News"},
    {"id": 14, "name": "Synth Sports"},
]


@pytest.fixture(autouse=True)
def _empty_list():
    def reset():
        current = config.get_settings()
        config.save_settings(current.model_copy(update={
            exclusions.SETTING: [], exclusions.DROPPED_SETTING: [],
        }))
    reset()
    yield
    reset()


def _store(entries, dropped=None):
    current = config.get_settings()
    config.save_settings(current.model_copy(update={
        exclusions.SETTING: entries, exclusions.DROPPED_SETTING: dropped or [],
    }))


def _stored():
    current = config.get_settings()
    return exclusions.stored_entries(current), exclusions.stored_dropped(current)


def _client(groups=None):
    client = AsyncMock()
    client.get_channel_groups.return_value = list(LIVE if groups is None else groups)
    return client


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

class TestReconcile:

    def test_a_matching_entry_is_kept(self):
        kept, dropped = exclusions.reconcile([{"id": 12, "name": "Synth Events"}], LIVE)
        assert kept == [{"id": 12, "name": "Synth Events"}] and dropped == []

    def test_restore_onto_other_ids_rebinds_by_name_and_never_applies_the_old_id(self):
        """Another Dispatcharr: the group is id 40 there, and 12 is a different group."""
        live = [{"id": 12, "name": "Other Group"}, {"id": 40, "name": "Synth Events"}]
        kept, dropped = exclusions.reconcile([{"id": 12, "name": "Synth Events"}], live)
        assert kept == [{"id": 40, "name": "Synth Events"}]
        assert dropped == []

    def test_a_reused_id_with_the_name_gone_is_dropped_not_applied(self):
        live = [{"id": 12, "name": "Kids"}]
        kept, dropped = exclusions.reconcile([{"id": 12, "name": "Synth Events"}], live)
        assert kept == []
        assert dropped[0]["id"] == 12 and dropped[0]["name"] == "Synth Events"
        assert '"Kids"' in dropped[0]["reason"] and "does not guess" in dropped[0]["reason"]

    def test_a_vanished_group_is_dropped(self):
        kept, dropped = exclusions.reconcile([{"id": 99, "name": "Gone"}], LIVE)
        assert kept == []
        assert dropped[0]["reason"] == 'No channel group named "Gone" exists in Dispatcharr.'

    def test_an_ambiguous_name_is_dropped(self):
        live = [{"id": 1, "name": "Twin"}, {"id": 2, "name": "Twin"}]
        kept, dropped = exclusions.reconcile([{"id": 9, "name": "Twin"}], live)
        assert kept == [] and "More than one" in dropped[0]["reason"]

    def test_two_entries_resolving_to_one_group_are_merged(self):
        live = [{"id": 40, "name": "Synth Events"}]
        stored = [{"id": 12, "name": "Synth Events"}, {"id": 40, "name": "Synth Events"}]
        kept, _ = exclusions.reconcile(stored, live)
        assert kept == [{"id": 40, "name": "Synth Events"}]

    def test_malformed_stored_entries_are_ignored(self):
        settings = SimpleNamespace(**{exclusions.SETTING: [
            {"id": 12, "name": "Synth Events"}, {"id": "12", "name": "x"}, {"id": 0, "name": "x"},
            {"id": 13}, "junk", {"id": True, "name": "x"},
        ]})
        assert exclusions.stored_entries(settings) == [{"id": 12, "name": "Synth Events"}]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestRoutes:

    async def test_get_returns_the_reconciled_list_and_persists_it(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}, {"id": 77, "name": "Gone"}])
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            response = await async_client.get(PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["groups"] == [{"id": 12, "name": "Synth Events"}]
        assert [d["name"] for d in body["dropped"]] == ["Gone"]
        assert _stored() == (body["groups"], body["dropped"])

    async def test_the_drop_notice_stays_until_dismissed(self, async_client):
        _store([{"id": 77, "name": "Gone"}])
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            first = (await async_client.get(PATH)).json()
            second = (await async_client.get(PATH)).json()
            dismissed = await async_client.put(PATH, json={"dismiss_dropped": True})
        assert first["dropped"] == second["dropped"] and len(second["dropped"]) == 1
        assert dismissed.status_code == 200, dismissed.text
        assert dismissed.json()["dropped"] == []
        assert _stored() == ([], [])

    async def test_an_unreadable_dispatcharr_returns_no_unverified_list(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}])
        client = _client()
        client.get_channel_groups.side_effect = RuntimeError("connection refused")
        with patch("routers.stream_warning_exclusions.get_client", return_value=client):
            response = await async_client.get(PATH)
        assert response.status_code == 503
        assert "Nothing was changed" in response.json()["detail"]
        assert _stored()[0] == [{"id": 12, "name": "Synth Events"}]

    async def test_put_replaces_the_list_with_live_names(self, async_client):
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()), \
             patch("routers.stream_warning_exclusions.journal.log_entry") as log_entry:
            response = await async_client.put(PATH, json={"group_ids": [13, 12, 13]})
        assert response.status_code == 200, response.text
        assert response.json()["groups"] == [{"id": 13, "name": "Synth News"}, {"id": 12, "name": "Synth Events"}]
        assert _stored()[0] == response.json()["groups"]
        log_entry.assert_called_once()
        assert log_entry.call_args.kwargs["after_value"] == {"groups": response.json()["groups"]}

    async def test_add_and_remove(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}, {"id": 13, "name": "Synth News"}])
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            response = await async_client.put(PATH, json={"add": [14], "remove": [12]})
        assert response.status_code == 200, response.text
        assert [g["id"] for g in response.json()["groups"]] == [13, 14]

    async def test_an_unknown_group_changes_nothing(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}])
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            response = await async_client.put(PATH, json={"group_ids": [12, 999]})
        assert response.status_code == 400
        assert "999" in response.json()["detail"] and "Nothing was changed" in response.json()["detail"]
        assert _stored()[0] == [{"id": 12, "name": "Synth Events"}]

    @pytest.mark.parametrize("body", [
        {},
        {"group_ids": [12], "add": [13]},
        {"add": [12], "remove": [12]},
        {"group_ids": [0]},
        {"group_ids": ["12"]},
        {"group_ids": [12], "unexpected": 1},
    ])
    async def test_malformed_edits_are_refused(self, async_client, body):
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            response = await async_client.put(PATH, json=body)
        assert response.status_code == 422, response.text

    async def test_rename_through_ecm_keeps_the_group_excluded(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}])
        client = _client()
        client.update_channel_group.return_value = {"id": 12, "name": "Synth Live Events"}
        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.patch("/api/channel-groups/12", json={"name": "Synth Live Events"})
        assert response.status_code == 200, response.text
        assert _stored()[0] == [{"id": 12, "name": "Synth Live Events"}]

        renamed_live = [{"id": 12, "name": "Synth Live Events"}, {"id": 13, "name": "Synth News"}]
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client(renamed_live)):
            body = (await async_client.get(PATH)).json()
        assert body == {"groups": [{"id": 12, "name": "Synth Live Events"}], "dropped": []}

    async def test_renaming_a_group_not_on_the_list_reads_nothing_extra(self, async_client):
        client = _client()
        client.update_channel_group.return_value = {"id": 13, "name": "Renamed"}
        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.patch("/api/channel-groups/13", json={"name": "Renamed"})
        assert response.status_code == 200
        client.get_channel_groups.assert_not_awaited()
        assert _stored()[0] == []

    async def test_a_rename_made_directly_in_dispatcharr_is_dropped_with_a_notice(self, async_client):
        _store([{"id": 12, "name": "Synth Events"}])
        renamed_live = [{"id": 12, "name": "Renamed Elsewhere"}]
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client(renamed_live)):
            body = (await async_client.get(PATH)).json()
        assert body["groups"] == []
        assert "Renamed Elsewhere" in body["dropped"][0]["reason"]


# ---------------------------------------------------------------------------
# Settings save and backups carry the list
# ---------------------------------------------------------------------------

class TestCarriedOver:

    def test_a_settings_form_save_keeps_the_list(self):
        from routers.settings import _merge_onto_stored_settings

        current = config.get_settings().model_copy(update={
            exclusions.SETTING: [{"id": 12, "name": "Synth Events"}],
        })
        merged = _merge_onto_stored_settings(current, {"theme": "dark"})
        assert merged[exclusions.SETTING] == [{"id": 12, "name": "Synth Events"}]

    def test_the_backup_settings_json_carries_it_unredacted(self):
        from routers.backup import _gather_settings

        _store([{"id": 12, "name": "Synth Events"}], [{"id": 9, "name": "Gone", "reason": "r"}])
        gathered = _gather_settings()
        assert gathered[exclusions.SETTING] == [{"id": 12, "name": "Synth Events"}]
        assert gathered[exclusions.DROPPED_SETTING] == [{"id": 9, "name": "Gone", "reason": "r"}]

    @pytest.mark.asyncio
    async def test_restore_onto_an_instance_with_different_group_ids(self, async_client, no_real_dns):
        """The archived list names id 12; on the new Dispatcharr the group is 40
        and 12 is someone else's group."""
        from routers.backup import _merge_settings_preserving_redacted

        archived = config.get_settings().model_dump(mode="json")
        archived[exclusions.SETTING] = [{"id": 12, "name": "Synth Events"}]
        restored = json.loads(_merge_settings_preserving_redacted(json.dumps(archived).encode()))
        assert restored[exclusions.SETTING] == [{"id": 12, "name": "Synth Events"}]
        _store(restored[exclusions.SETTING])

        new_instance = [{"id": 12, "name": "Someone Else"}, {"id": 40, "name": "Synth Events"}]
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client(new_instance)):
            body = (await async_client.get(PATH)).json()
        assert body == {"groups": [{"id": 40, "name": "Synth Events"}], "dropped": []}


# ---------------------------------------------------------------------------
# Auth: admin-only writes; the MCP key reads and edits in every posture
# ---------------------------------------------------------------------------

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
    runtime = SimpleNamespace(mcp_api_key="synthetic-inbound-client-key-r8wd3")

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


def test_both_routes_are_on_the_mcp_allow_list():
    assert ("GET", PATH) in MCP_ALLOWED_ROUTES
    assert ("PUT", PATH) in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestAuth:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_reads_and_edits_the_list(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        body = {"group_ids": [12, 14]}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            put = await async_client.put(PATH, content=raw, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {sidecar.credentials.backend_key}",
                MCP_CLAIM_HEADER: issue_test_claim(sidecar.credentials, "PUT", PATH, body),
            })
            get = await async_client.get(PATH, headers={
                "Authorization": f"Bearer {sidecar.credentials.backend_key}",
                MCP_CLAIM_HEADER: issue_test_claim(sidecar.credentials, "GET", PATH, None),
            })
        assert put.status_code == 200, put.text
        assert get.status_code == 200, get.text
        assert [g["id"] for g in get.json()["groups"]] == [12, 14]

    async def test_a_non_admin_may_read_but_not_edit(self, async_client, test_session, sidecar):
        user = User(username=f"viewer-{uuid.uuid4().hex[:8]}", is_admin=False, is_active=True, auth_provider="local")
        test_session.add(user)
        test_session.commit()
        headers = {"Authorization": f"Bearer {create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)}"}
        with patch("routers.stream_warning_exclusions.get_client", return_value=_client()):
            read = await async_client.get(PATH, headers=headers)
            write = await async_client.put(PATH, json={"group_ids": [12]}, headers=headers)
        assert read.status_code == 200, read.text
        assert write.status_code == 403
        assert "channels-without-streams warning" in write.json()["detail"]
        assert _stored()[0] == []
