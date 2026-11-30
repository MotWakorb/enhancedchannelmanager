"""GET /api/health/container is behind auth (bead enhancedchannelmanager-02w5y).

With auth enabled an anonymous caller must get 401, while the public
/api/health stays open and carries no container classifications.
"""
from unittest.mock import patch

import pytest

from auth import settings as auth_settings
from auth.tokens import create_access_token
from models import User


@pytest.fixture
def auth_client(async_client, monkeypatch, tmp_path):
    monkeypatch.setattr(auth_settings, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(auth_settings, "AUTH_CONFIG_FILE", tmp_path / "auth_settings.json")
    monkeypatch.setattr(auth_settings, "_cached_auth_settings", None)
    monkeypatch.setattr(auth_settings, "_cached_auth_settings_signature", None)
    settings = auth_settings.AuthSettings(require_auth=True, setup_complete=True)
    settings.jwt.secret_key = "synthetic-02w5y-signing-key-" * 3
    assert auth_settings.save_auth_settings(settings)
    return async_client


@pytest.fixture
def operator_headers(auth_client, test_session):
    # Deliberately NOT an admin: the route needs a signed-in user, not an admin.
    user = User(username="plain-operator", is_admin=False, is_active=True)
    test_session.add(user)
    test_session.commit()
    test_session.refresh(user)
    token = create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_anonymous_gets_401(auth_client):
    response = await auth_client.get("/api/health/container")
    assert response.status_code == 401
    assert "config_storage" not in response.text


@pytest.mark.asyncio
async def test_authenticated_non_admin_gets_the_labels(auth_client, operator_headers):
    with patch(
        "routers.health.container_metadata",
        return_value={"config_storage": "layer", "interpreter": "image_venv"},
    ):
        response = await auth_client.get("/api/health/container", headers=operator_headers)
    assert response.status_code == 200
    assert response.json() == {"config_storage": "layer", "interpreter": "image_venv"}


@pytest.mark.asyncio
async def test_public_health_stays_open_and_has_no_container_key(auth_client):
    response = await auth_client.get("/api/health")
    assert response.status_code == 200
    assert "container" not in response.json()
