"""Routes for auto-hiding channels whose streams all fail probes (bead vw2e3).

``/api/channel-health-visibility``: settings (GET, admin PATCH), preview,
the channels ECM hid, and show-now (admin). Pinned here: validation (the
outage guard is 1-100, flags are from a fixed list, any other field is refused
by name), turning the feature on is refused with the reason when Dispatcharr
is older than 0.25 or its version cannot be read (nothing saved), settings
changes are journaled and persist in settings.json (so backups carry them),
non-admins may read but not write, and the MCP sidecar reaches every route in
all three auth postures with no field refused to it.
"""
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import config
from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import AutoHiddenChannel, JournalEntry, User
from tests.unit.test_vw2e3_auto_hide_broken_channels import FakeDispatcharr, _channel

BASE = "/api/channel-health-visibility"
SETTINGS = f"{BASE}/settings"
FIELDS = ("auto_hide_broken_channels_enabled", "auto_hide_broken_flags", "auto_hide_outage_guard_percent")


@pytest.fixture(autouse=True)
def _defaults():
    def reset():
        current = config.get_settings()
        config.save_settings(current.model_copy(update={
            "auto_hide_broken_channels_enabled": False,
            "auto_hide_broken_flags": ["black_screen", "low_fps"],
            "auto_hide_outage_guard_percent": 25,
        }))
    reset()
    yield
    reset()


@pytest.fixture
def dispatcharr():
    client = FakeDispatcharr([_channel(1, [11]), _channel(2, [21], hidden=True)])
    with patch("routers.channel_health_visibility.get_client", return_value=client):
        yield client


def _old_dispatcharr(version="0.24.0"):
    client = FakeDispatcharr([_channel(1, [11])], version=version)
    return patch("routers.channel_health_visibility.get_client", return_value=client)


@pytest.mark.asyncio
class TestSettings:

    async def test_defaults_are_off_25_percent(self, async_client, dispatcharr):
        response = await async_client.get(SETTINGS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["enabled"] is False
        assert body["outage_guard_percent"] == 25
        assert body["broken_flags"] == ["black_screen", "low_fps"]
        assert body["available_flags"] == ["black_screen", "low_fps", "low_bitrate"]
        assert body["support"]["supported"] is True and body["support"]["min_dispatcharr_version"] == "0.25"

    async def test_patch_saves_journals_and_persists(self, async_client, test_session, dispatcharr):
        response = await async_client.patch(SETTINGS, json={
            "enabled": True, "outage_guard_percent": 40, "broken_flags": ["low_bitrate", "black_screen"],
        })
        assert response.status_code == 200, response.text
        assert response.json()["broken_flags"] == ["black_screen", "low_bitrate"]
        config.clear_settings_cache()
        stored = config.get_settings()
        assert stored.auto_hide_broken_channels_enabled is True
        assert stored.auto_hide_outage_guard_percent == 40
        entry = test_session.query(JournalEntry).filter_by(category="settings").one()
        assert json.loads(entry.after_value)["outage_guard_percent"] == 40
        assert json.loads(entry.before_value)["enabled"] is False

    @pytest.mark.parametrize("value", [0, 101, -5, "25", 25.5, None])
    async def test_guard_must_be_1_to_100(self, async_client, dispatcharr, value):
        response = await async_client.patch(SETTINGS, json={"outage_guard_percent": value})
        if value is None:
            assert response.status_code == 422  # nothing to change
        else:
            assert response.status_code == 422, response.text
        assert config.get_settings().auto_hide_outage_guard_percent == 25

    @pytest.mark.parametrize("value", [1, 100])
    async def test_guard_bounds_are_accepted(self, async_client, dispatcharr, value):
        response = await async_client.patch(SETTINGS, json={"outage_guard_percent": value})
        assert response.status_code == 200, response.text
        assert response.json()["outage_guard_percent"] == value

    async def test_unknown_flag_is_refused(self, async_client, dispatcharr):
        response = await async_client.patch(SETTINGS, json={"broken_flags": ["stalled"]})
        assert response.status_code == 422
        assert "stalled" in response.text

    async def test_an_unknown_field_is_refused_by_name(self, async_client, dispatcharr):
        response = await async_client.patch(SETTINGS, json={"enabled": True, "hide_everything": True})
        assert response.status_code == 422
        assert "hide_everything" in response.text
        assert config.get_settings().auto_hide_broken_channels_enabled is False

    @pytest.mark.parametrize("version", ["0.24.0", "0.20.3"])
    async def test_turning_on_before_025_is_refused_with_the_reason(self, async_client, version):
        with _old_dispatcharr(version):
            response = await async_client.patch(SETTINGS, json={"enabled": True})
            read = await async_client.get(SETTINGS)
        assert response.status_code == 409
        assert "0.25" in response.json()["detail"] and version in response.json()["detail"]
        assert config.get_settings().auto_hide_broken_channels_enabled is False
        assert read.json()["support"]["supported"] is False
        assert "0.25" in read.json()["support"]["reason"]

    async def test_turning_off_and_the_guard_still_work_before_025(self, async_client):
        with _old_dispatcharr():
            response = await async_client.patch(SETTINGS, json={"enabled": False, "outage_guard_percent": 30})
        assert response.status_code == 200, response.text

    async def test_unreadable_version_refuses_turning_on(self, async_client):
        client = FakeDispatcharr([])
        client.get_version = AsyncMock(side_effect=RuntimeError("down"))
        with patch("routers.channel_health_visibility.get_client", return_value=client):
            response = await async_client.patch(SETTINGS, json={"enabled": True})
        assert response.status_code == 409
        assert "could not read the Dispatcharr version" in response.json()["detail"]

    async def test_a_general_settings_save_keeps_the_feature_settings(self, async_client, dispatcharr):
        await async_client.patch(SETTINGS, json={"enabled": True, "outage_guard_percent": 60})
        from tests.routers.test_mowyv_settings_save_carries_unsubmitted_fields import _no_form_fields

        assert set(FIELDS) <= set(_no_form_fields())


@pytest.mark.asyncio
class TestPreviewChannelsShow:

    async def test_preview_and_channels(self, async_client, dispatcharr):
        preview = await async_client.get(f"{BASE}/preview")
        assert preview.status_code == 200, preview.text
        assert set(preview.json()) >= {"would_hide", "would_show", "blocked_by_guard", "guard", "support"}
        assert dispatcharr.patches == []
        channels = await async_client.get(f"{BASE}/channels")
        assert channels.status_code == 200 and channels.json() == {"channels": []}

    async def test_show_now_for_a_channel_ecm_hid(self, async_client, test_session, dispatcharr):
        dispatcharr.channels[1]["hidden_from_output"] = True
        test_session.add(AutoHiddenChannel(
            channel_id=1, channel_uuid=dispatcharr.channels[1]["uuid"], channel_name="Synth Channel 1",
            state="hidden", reason="All 1 stream broken",
        ))
        test_session.commit()
        response = await async_client.post(f"{BASE}/channels/1/show")
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "operator_shown"
        assert dispatcharr.patches == [(1, {"hidden_from_output": False})]

    async def test_show_now_refuses_a_hand_hidden_channel(self, async_client, dispatcharr):
        response = await async_client.post(f"{BASE}/channels/2/show")
        assert response.status_code == 404
        assert "did not hide" in response.json()["detail"]
        assert dispatcharr.patches == []

    async def test_show_now_is_refused_before_025(self, async_client, test_session):
        test_session.add(AutoHiddenChannel(channel_id=1, channel_name="x", state="hidden", reason="r"))
        test_session.commit()
        with _old_dispatcharr():
            response = await async_client.post(f"{BASE}/channels/1/show")
        assert response.status_code == 409


# ---------------------------------------------------------------------------
# Auth: admin-only writes; the MCP key reaches every route in every posture
# ---------------------------------------------------------------------------

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

ROUTES = [
    ("GET", SETTINGS, "/api/channel-health-visibility/settings"),
    ("PATCH", SETTINGS, "/api/channel-health-visibility/settings"),
    ("GET", f"{BASE}/preview", "/api/channel-health-visibility/preview"),
    ("GET", f"{BASE}/channels", "/api/channel-health-visibility/channels"),
    ("POST", f"{BASE}/channels/1/show", "/api/channel-health-visibility/channels/{channel_id}/show"),
]


@pytest.fixture
def sidecar(tmp_path):
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key="synthetic-inbound-client-key-vw2e3")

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


async def _as_sidecar(async_client, credentials, method, path, body=None):
    headers = {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
    }
    if body is None:
        return await async_client.request(method, path, headers=headers)
    headers["Content-Type"] = "application/json"
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.request(method, path, content=raw, headers=headers)


def test_every_route_is_on_the_mcp_allow_list():
    for method, _path, template in ROUTES:
        assert (method, template) in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestAuth:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_reads_changes_and_shows(self, async_client, test_session, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        dispatcharr.channels[1]["hidden_from_output"] = True
        test_session.add(AutoHiddenChannel(
            channel_id=1, channel_uuid=dispatcharr.channels[1]["uuid"], channel_name="Synth Channel 1",
            state="hidden", reason="All 1 stream broken",
        ))
        test_session.commit()
        bodies = {"PATCH": {"enabled": True, "outage_guard_percent": 30, "broken_flags": ["black_screen"]}}
        for method, path, _template in ROUTES:
            response = await _as_sidecar(async_client, sidecar.credentials, method, path, bodies.get(method))
            assert response.status_code == 200, (method, path, response.text)
        assert config.get_settings().auto_hide_outage_guard_percent == 30
        assert dispatcharr.patches == [(1, {"hidden_from_output": False})]

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_is_refused_unknown_fields_by_name(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "PATCH", SETTINGS, {"enabled": True, "channel_ids": [1]},
        )
        assert response.status_code == 422
        assert "channel_ids" in response.text
        assert config.get_settings().auto_hide_broken_channels_enabled is False

    async def test_a_non_admin_may_read_but_not_write(self, async_client, test_session, sidecar, dispatcharr):
        user = User(username=f"viewer-{uuid.uuid4().hex[:8]}", is_admin=False, is_active=True, auth_provider="local")
        test_session.add(user)
        test_session.commit()
        headers = {"Authorization": f"Bearer {create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)}"}
        for path in (SETTINGS, f"{BASE}/preview", f"{BASE}/channels"):
            assert (await async_client.get(path, headers=headers)).status_code == 200
        write = await async_client.patch(SETTINGS, json={"enabled": True}, headers=headers)
        show = await async_client.post(f"{BASE}/channels/1/show", headers=headers)
        assert write.status_code == 403 and "auto-hide settings" in write.json()["detail"]
        assert show.status_code == 403 and "auto-hid" in show.json()["detail"]
        assert config.get_settings().auto_hide_broken_channels_enabled is False
