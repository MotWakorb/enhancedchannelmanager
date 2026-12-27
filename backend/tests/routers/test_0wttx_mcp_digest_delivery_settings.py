"""bead enhancedchannelmanager-0wttx: the MCP sidecar cannot choose who gets
the M3U digest, or make it send.

THE PROBLEM
-----------

The sidecar may not send a digest directly: the ``m3u_digest`` task (bead
8mijk) and ``POST /api/m3u/digest/test`` (bead 9kwzp.6) both refuse it. But
``PUT /api/m3u/digest/settings`` is on ``MCP_ALLOWED_ROUTES``, and so are
``POST /api/m3u/refresh`` and the ``m3u_refresh`` / ``m3u_change_monitor``
tasks, which call ``send_immediate_digest`` after a refresh. So the sidecar
could set ``email_recipients`` to an address it chose, ``frequency`` to
``immediate`` and ``enabled`` to true, then refresh an account: the digest went
to its recipients, a send it cannot trigger directly.

THE RULE
--------

The sidecar may not change the digest's delivery settings:
``auth.mcp_capabilities.MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS`` (``enabled``,
``frequency``, ``email_recipients``, ``send_to_discord``, ``send_to_webhook``).
A request from the sidecar that changes any of them is refused whole with a
403 naming them, before any write, in every auth posture. Sending a field with
its stored value is not a change and passes. The content settings (what a
digest reports) stay open to it. Human callers are unaffected.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware, a real projected
sidecar credential and a signed claim, against the test database; a refusal is
proved by the stored row staying as it was.
"""

import ast
import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auth.mcp_capabilities import MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import M3UDigestSettings, User
from routers.m3u_digest import M3UDigestSettingsUpdate


SETTINGS_PATH = "/api/m3u/digest/settings"
MCP_TOOLS_M3U = Path(__file__).resolve().parents[3] / "mcp-server" / "tools" / "m3u.py"
PUBLIC_KEY = "synthetic-inbound-client-key-0wttx"
CHOSEN_RECIPIENT = "chosen-by-mcp@example.invalid"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

# The decision, pinned per request field: delivery settings decide whether a
# digest is sent and to whom, content settings decide what it reports.
DELIVERY = {"enabled", "frequency", "email_recipients", "send_to_discord", "send_to_webhook"}
CONTENT = {
    "include_group_changes", "include_stream_changes", "show_detailed_list",
    "min_changes_threshold", "exclude_group_patterns", "exclude_stream_patterns",
    "include_group_patterns", "include_stream_patterns", "account_ids",
}

# The stored row every test starts from: an operator's own delivery choice.
STORED = dict(
    enabled=False,
    frequency="daily",
    send_to_discord=False,
    send_to_webhook=False,
    include_group_changes=True,
    include_stream_changes=True,
    show_detailed_list=True,
    min_changes_threshold=1,
)
STORED_RECIPIENTS = ["operator@example.invalid"]

# A value that changes each delivery field from STORED.
CHANGED = {
    "enabled": True,
    "frequency": "immediate",
    "email_recipients": [CHOSEN_RECIPIENT],
    "send_to_discord": True,
    "send_to_webhook": True,
}
# The same fields sent with their stored values.
UNCHANGED = {
    "enabled": False,
    "frequency": "daily",
    "email_recipients": STORED_RECIPIENTS,
    "send_to_discord": False,
    "send_to_webhook": False,
}


@pytest.fixture
def stored(test_session):
    row = M3UDigestSettings(**STORED)
    row.set_email_recipients(STORED_RECIPIENTS)
    test_session.add(row)
    test_session.commit()
    return row


def _snapshot(test_session) -> dict:
    test_session.expire_all()
    row = test_session.query(M3UDigestSettings).one()
    return {
        "enabled": row.enabled,
        "frequency": row.frequency,
        "email_recipients": row.get_email_recipients(),
        "send_to_discord": row.send_to_discord,
        "send_to_webhook": row.send_to_webhook,
        "min_changes_threshold": row.min_changes_threshold,
        "show_detailed_list": row.show_detailed_list,
    }


STORED_SNAPSHOT = {
    "enabled": False,
    "frequency": "daily",
    "email_recipients": STORED_RECIPIENTS,
    "send_to_discord": False,
    "send_to_webhook": False,
    "min_changes_threshold": 1,
    "show_detailed_list": True,
}


@pytest.fixture
def sidecar(tmp_path):
    """Project real sidecar credentials and pin the posture at every read site."""
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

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
            set_posture=lambda name: state.__setitem__(
                "settings", AuthSettings(**POSTURES[name])
            ),
        )


async def _put_as_sidecar(async_client, credentials, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.put(
        SETTINGS_PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "PUT", SETTINGS_PATH, body),
        },
    )


def _admin_token(test_session) -> str:
    user = User(
        username=f"admin-{uuid.uuid4().hex[:8]}",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


class TestEveryDigestSettingHasAnMCPDecision:

    def test_every_request_field_is_classified(self):
        """A new digest setting fails here until someone decides whether MCP may change it."""
        assert set(M3UDigestSettingsUpdate.model_fields) == DELIVERY | CONTENT
        assert not DELIVERY & CONTENT

    def test_the_server_refuses_exactly_the_delivery_settings(self):
        assert set(MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS) == DELIVERY

    def test_the_mcp_tool_says_which_settings_it_may_not_change(self):
        """``update_m3u_digest_settings`` lists the refused settings in its
        docstring, which is the tool description the agent reads."""
        tree = ast.parse(MCP_TOOLS_M3U.read_text())
        docstrings = [
            ast.get_docstring(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "update_m3u_digest_settings"
        ]
        assert len(docstrings) == 1
        match = re.search(r"Refused for MCP:(.*?)\.\n", docstrings[0], re.S)
        assert match is not None, docstrings[0]
        advertised = {name.strip() for name in match.group(1).split(",")}
        assert advertised == set(MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS)


@pytest.mark.asyncio
class TestTheSidecarCannotChangeDelivery:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("field", sorted(DELIVERY))
    async def test_each_delivery_setting_is_refused(
        self, async_client, test_session, stored, sidecar, posture, field
    ):
        sidecar.set_posture(posture)
        response = await _put_as_sidecar(async_client, sidecar.credentials, {field: CHANGED[field]})
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert "MCP service principal" in detail
        assert field in detail
        assert _snapshot(test_session) == STORED_SNAPSHOT

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_indirect_send_setup_is_refused_whole(
        self, async_client, test_session, stored, sidecar, posture
    ):
        """The bead's chain: recipients it chose, sent immediately, switched on."""
        sidecar.set_posture(posture)
        body = {
            "email_recipients": [CHOSEN_RECIPIENT],
            "frequency": "immediate",
            "enabled": True,
            "min_changes_threshold": 5,
        }
        response = await _put_as_sidecar(async_client, sidecar.credentials, body)
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        for field in ("email_recipients", "frequency", "enabled"):
            assert field in detail
        assert "min_changes_threshold" not in detail
        # Nothing in the request was applied, the allowed field included.
        assert _snapshot(test_session) == STORED_SNAPSHOT

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sending_the_stored_delivery_values_is_not_a_change(
        self, async_client, test_session, stored, sidecar, posture
    ):
        sidecar.set_posture(posture)
        response = await _put_as_sidecar(
            async_client, sidecar.credentials, {**UNCHANGED, "show_detailed_list": False},
        )
        assert response.status_code == 200, response.text
        assert _snapshot(test_session) == {**STORED_SNAPSHOT, "show_detailed_list": False}

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_content_settings_stay_open_to_the_sidecar(
        self, async_client, test_session, stored, sidecar, posture
    ):
        sidecar.set_posture(posture)
        body = {
            "min_changes_threshold": 3,
            "show_detailed_list": False,
            "include_group_changes": False,
            "exclude_group_patterns": ["^Adult"],
            "account_ids": [7],
        }
        response = await _put_as_sidecar(async_client, sidecar.credentials, body)
        assert response.status_code == 200, response.text
        snapshot = _snapshot(test_session)
        assert snapshot["min_changes_threshold"] == 3
        assert snapshot["show_detailed_list"] is False
        assert snapshot["email_recipients"] == STORED_RECIPIENTS


@pytest.mark.asyncio
class TestHumanCallersAreUnaffected:

    async def test_a_human_admin_may_change_delivery(
        self, async_client, test_session, stored, sidecar
    ):
        response = await async_client.put(
            SETTINGS_PATH,
            json=CHANGED,
            headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        snapshot = _snapshot(test_session)
        assert snapshot["email_recipients"] == [CHOSEN_RECIPIENT]
        assert snapshot["frequency"] == "immediate"

    @pytest.mark.parametrize("posture", ["auth-disabled", "first-run"])
    async def test_an_anonymous_caller_without_auth_may_change_delivery(
        self, async_client, test_session, stored, sidecar, posture
    ):
        sidecar.set_posture(posture)
        response = await async_client.put(SETTINGS_PATH, json=CHANGED)
        assert response.status_code == 200, response.text
        assert _snapshot(test_session)["email_recipients"] == [CHOSEN_RECIPIENT]
