"""Generic webhook alert method over the API (GH #1026 part 2, bead 8hatb).

Seams under test: create/update validation (the shared SSRF chokepoint at save
time), persistence, read masking (URL and every header VALUE), the PATCH
keep-the-stored-secret rule, which keeps a masked header only while the URL is
unchanged so a stored bearer can never be re-aimed at a new host, the
owned-instance human-admin write gate ntfy already has, and the test-send
endpoint. Credential fixtures are angle-bracket placeholders
(docs/pytest_conventions.md).
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import alert_methods
from alert_methods_webhook import WebhookMethod
from models import AlertMethod
from security import ssrf
from security.ssrf import SSRFMode
from tests.conftest import patch_ssrf_dns

MASK = "********"
URL = "https://hooks.example.com/api/webhook/<synthetic-hook-id>"
OTHER_URL = "https://collector.example.net/ingest"
BEARER = "Bearer <synthetic-webhook-bearer>"
API_KEY = "<synthetic-x-api-key>"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _webhook_registered(monkeypatch):
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)


def _row(session, config):
    row = AlertMethod(
        name="Home Assistant", method_type="webhook", enabled=True,
        config=json.dumps(config), notify_info=False, notify_success=True,
        notify_warning=True, notify_error=True,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _stored(session, row_id):
    session.expire_all()
    return json.loads(session.get(AlertMethod, row_id).config)


def _body(**config):
    values = {"webhook_url": URL, "headers": {"Authorization": BEARER, "X-Api-Key": API_KEY}}
    values.update(config)
    return {"name": "Home Assistant", "method_type": "webhook", "config": values}


class TestCreate:
    async def test_types_list_webhook(self, async_client):
        response = await async_client.get("/api/alert-methods/types")
        assert response.status_code == 200
        entry = next(t for t in response.json() if t["type"] == "webhook")
        assert entry["required_fields"] == ["webhook_url"]

    async def test_create_persists_and_reads_masked(self, async_client, test_session):
        with patch_ssrf_dns(PUBLIC_IP):
            response = await async_client.post("/api/alert-methods", json=_body(timeout_seconds=5))
        assert response.status_code == 200, response.text
        row_id = response.json()["id"]

        assert _stored(test_session, row_id) == {
            "webhook_url": URL,
            "headers": {"Authorization": BEARER, "X-Api-Key": API_KEY},
            "timeout_seconds": 5,
        }

        for path in ("/api/alert-methods", f"/api/alert-methods/{row_id}"):
            read = await async_client.get(path)
            assert read.status_code == 200
            text = read.text
            assert "<synthetic-hook-id>" not in text
            assert "<synthetic-webhook-bearer>" not in text
            assert API_KEY not in text
        record = (await async_client.get(f"/api/alert-methods/{row_id}")).json()
        assert record["config"] == {
            "webhook_url": MASK,
            "headers": {"Authorization": MASK, "X-Api-Key": MASK},
            "timeout_seconds": 5,
        }

    @pytest.mark.parametrize("url, ips", [
        ("https://169.254.169.254/latest/meta-data/", ()),
        ("https://hooks.example.com/x", ("169.254.169.254",)),
        # AWS IMDS inside IPv6 ULA (ULA itself is the LAN band since bead m1s9w)
        ("https://[fd00:ec2::254]/x", ()),
        ("ftp://hooks.example.com/x", ()),
    ])
    async def test_create_refuses_ssrf_targets(self, async_client, test_session, url, ips):
        with patch_ssrf_dns(*(ips or (PUBLIC_IP,))):
            response = await async_client.post("/api/alert-methods", json=_body(webhook_url=url, headers={}))
        assert response.status_code == 400
        assert test_session.query(AlertMethod).filter_by(method_type="webhook").count() == 0

    async def test_create_refuses_private_target_in_public_only_mode(self, async_client, monkeypatch):
        monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)
        with patch_ssrf_dns("192.168.1.10"):
            response = await async_client.post("/api/alert-methods", json=_body())
        assert response.status_code == 400
        assert "outbound address policy" in response.json()["detail"]


class TestUpdate:
    async def test_masked_url_and_headers_keep_stored_values(self, async_client, test_session):
        row = _row(test_session, {"webhook_url": URL, "headers": {"Authorization": BEARER}})
        with patch_ssrf_dns(PUBLIC_IP):
            response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
                "config": {"webhook_url": MASK, "headers": {"authorization": MASK, "X-Extra": "1"}},
            })
        assert response.status_code == 200, response.text
        assert _stored(test_session, row.id) == {
            "webhook_url": URL,
            "headers": {"authorization": BEARER, "X-Extra": "1"},
        }

    async def test_new_url_never_inherits_a_stored_header(self, async_client, test_session):
        row = _row(test_session, {"webhook_url": URL, "headers": {"Authorization": BEARER}})
        with patch_ssrf_dns(PUBLIC_IP):
            response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
                "config": {"webhook_url": OTHER_URL, "headers": {"Authorization": MASK}},
            })
        assert response.status_code == 400
        assert "masked placeholder" in response.json()["detail"]
        assert _stored(test_session, row.id)["webhook_url"] == URL

    async def test_new_url_with_retyped_header_saves(self, async_client, test_session):
        row = _row(test_session, {"webhook_url": URL, "headers": {"Authorization": BEARER}})
        with patch_ssrf_dns(PUBLIC_IP):
            response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
                "config": {"webhook_url": OTHER_URL, "headers": {"Authorization": "Bearer <new>"}},
            })
        assert response.status_code == 200
        assert _stored(test_session, row.id) == {
            "webhook_url": OTHER_URL, "headers": {"Authorization": "Bearer <new>"},
        }

    async def test_update_revalidates_ssrf(self, async_client, test_session):
        row = _row(test_session, {"webhook_url": URL})
        with patch_ssrf_dns("169.254.169.254"):
            response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
                "config": {"webhook_url": "https://rebound.example.com/x"},
            })
        assert response.status_code == 400
        assert _stored(test_session, row.id) == {"webhook_url": URL}


class TestOwnedInstanceWriteGate:
    """Like ntfy, a webhook names an arbitrary outbound destination."""

    @pytest.mark.parametrize("operation", ["post", "patch"])
    async def test_anonymous_owned_auth_disabled_instance_refused(self, operation, async_client, test_session):
        path, request = "/api/alert-methods", _body()
        if operation == "patch":
            row = _row(test_session, {"webhook_url": URL})
            path, request = f"/api/alert-methods/{row.id}", {"config": {"webhook_url": OTHER_URL}}
        auth_settings = MagicMock(require_auth=False, setup_complete=True)
        with patch("auth.dependencies.get_auth_settings", return_value=auth_settings), patch(
            "auth.dependencies.instance_has_operator_identity", return_value=True
        ), patch(
            "auth.dependencies.get_current_user",
            new=AsyncMock(side_effect=HTTPException(status_code=401, detail="Not authenticated")),
        ), patch_ssrf_dns(PUBLIC_IP):
            response = await getattr(async_client, operation)(path, json=request)
        assert response.status_code == 401


class TestLogScrubberRegistration:
    """Security review W-1: header values reach the process-wide scrubber
    only after a successful save, and only when they look like credentials.

    The persistent-log sweep has no minimum length, so registering
    ``Priority: 4`` rewrote every ``4`` in the log, notifications and journal.
    API reads and backups still mask EVERY header value (TestCreate)."""

    @staticmethod
    def _forms():
        import log_utils

        return set(log_utils.get_registered_sensitive_value_forms())

    async def test_refused_save_registers_nothing(self, async_client):
        bearer = "Bearer <synthetic-refused-bearer>"
        with patch_ssrf_dns("169.254.169.254"):
            response = await async_client.post("/api/alert-methods", json=_body(
                webhook_url="https://refused.example.com/<synthetic-refused-path>",
                headers={"Authorization": bearer, "Priority": "4"},
            ))
        assert response.status_code == 400
        forms = self._forms()
        assert bearer not in forms
        assert "https://refused.example.com/<synthetic-refused-path>" not in forms
        assert "4" not in forms

    async def test_short_plain_headers_are_not_swept_but_auth_is(self, async_client):
        import log_utils
        from log_utils import redact_stored_credentials

        with patch_ssrf_dns(PUBLIC_IP):
            response = await async_client.post("/api/alert-methods", json=_body(
                headers={"Authorization": "Bearer x", "Priority": "4", "Tags": "warning"},
            ))
        assert response.status_code == 200, response.text
        forms = self._forms()
        assert "4" not in forms and "warning" not in forms
        assert "Bearer x" in forms

        text = "M3U refresh warning: 4 streams"
        assert redact_stored_credentials(text) == text
        assert log_utils._redact_persistent_string(text) == text
        assert "Bearer x" not in log_utils._redact_persistent_string("sent Bearer x to hook")


class TestSendTest:
    async def test_test_endpoint_reports_the_webhook_result(self, async_client, test_session):
        row = _row(test_session, {"webhook_url": URL, "headers": {"Authorization": BEARER}})
        with patch.object(WebhookMethod, "_post", new=AsyncMock(return_value=False)):
            response = await async_client.post(f"/api/alert-methods/{row.id}/test")
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["message"].startswith("Test failed")
        assert "<synthetic" not in response.text
