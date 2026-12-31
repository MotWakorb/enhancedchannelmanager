"""bead enhancedchannelmanager-svpj0: radio flag routes, edits, merges, MCP.

* ``PATCH /api/channels/{id}`` takes ``is_radio``. ECM writes it to
  ``override.is_radio`` on a channel Dispatcharr auto-created (an M3U refresh
  resets that channel's own flag) and to ``is_radio`` otherwise. It refuses
  ``effective_is_radio`` by name (derived, never written back) and refuses a
  radio write on a Dispatcharr older than 0.32 or of unknown version (409,
  nothing sent). An edit that does not touch the flag sends no flag.
* Edit Mode's bulk commit does the same per ``updateChannel`` operation.
* ``POST /api/channels/merge`` keeps the flag on the new merged channel; the
  bulk merge keeps its target and sends no flag.
* ``PATCH /api/streams/{id}/radio`` changes only a custom stream; a provider
  stream is refused with the reason, any other field by name.
* MCP: the stream route is allow-listed; the sidecar may use both writes in
  every auth posture and is refused the same fields as a human.

Dispatcharr shapes come from ``fixtures/dispatcharr_v019_shapes_recorded.json``.
"""

from __future__ import annotations

import asyncio as _asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import dispatcharr_feature_gates
from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
SHAPES = json.loads(FIXTURE.read_text())["shapes"]
MANUAL = SHAPES["channel_is_radio"]["exchanges"]["channel_create_default"]["body"]
AUTO = SHAPES["channel_is_radio"]["exchanges"]["auto_created_channel_get_after_override"]["body"]
CUSTOM_STREAM = SHAPES["stream_is_radio"]["exchanges"]["custom_stream_create_is_radio"]["body"]
PROVIDER_STREAM = SHAPES["stream_is_radio"]["exchanges"]["provider_stream_get_after_patch"]["body"]

PUBLIC_KEY = "synthetic-inbound-client-key-svpj0-radio"
POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    dispatcharr_feature_gates._version_cache.clear()
    yield
    dispatcharr_feature_gates._version_cache.clear()


def _journal_double():
    double = MagicMock()
    double.log_entries.return_value = True
    double.log_entry.return_value = MagicMock()
    double.get_request_batch_id.return_value = "batch-svpj0"
    return double


def _dispatcharr(channels=(), streams=(), version="0.35.1", version_error=None):
    by_id = {c["id"]: dict(c) for c in channels}
    stream_by_id = {s["id"]: dict(s) for s in streams}
    client = AsyncMock()
    if version_error is not None:
        client.get_version = AsyncMock(side_effect=version_error)
    else:
        client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})

    async def _get_channel(cid):
        return dict(by_id[cid])

    async def _update_channel(cid, data):
        by_id[cid].update(data)
        return dict(by_id[cid])

    async def _get_stream(sid):
        return dict(stream_by_id[sid])

    async def _update_stream(sid, data):
        stream_by_id[sid].update(data)
        return dict(stream_by_id[sid])

    client.get_channel.side_effect = _get_channel
    client.update_channel.side_effect = _update_channel
    client.get_stream.side_effect = _get_stream
    client.update_stream.side_effect = _update_stream
    client.get_channels.return_value = {"results": list(by_id.values()), "count": len(by_id), "next": None}
    client.get_streams_by_ids.return_value = []
    client.get_channel_profiles.return_value = []
    client.get_channel_groups.return_value = [{"id": 1, "name": "Default Group"}]
    client.get_logos.return_value = {"results": [], "next": None}
    return client


@pytest.fixture
def journal_double():
    double = _journal_double()
    with patch("routers.channels.journal", double):
        yield double


# ---------------------------------------------------------------------------
# PATCH /api/channels/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestChannelPatch:

    async def _patch(self, async_client, client, channel_id, body):
        with patch("routers.channels.get_client", return_value=client):
            return await async_client.patch(f"/api/channels/{channel_id}", json=body)

    async def test_manual_channel_gets_is_radio(self, async_client, journal_double):
        client = _dispatcharr([MANUAL])
        response = await self._patch(async_client, client, MANUAL["id"], {"is_radio": True})
        assert response.status_code == 200, response.text
        client.update_channel.assert_awaited_once_with(MANUAL["id"], {"is_radio": True})

    async def test_auto_created_channel_gets_the_override(self, async_client, journal_double):
        client = _dispatcharr([AUTO])
        response = await self._patch(async_client, client, AUTO["id"], {"is_radio": True})
        assert response.status_code == 200, response.text
        client.update_channel.assert_awaited_once_with(AUTO["id"], {"override": {"is_radio": True}})

    async def test_the_edit_is_journaled_against_the_effective_flag(self, async_client, journal_double):
        # AUTO's base is_radio may differ from its effective (override) value;
        # the row says what the operator saw change.
        client = _dispatcharr([AUTO])
        await self._patch(async_client, client, AUTO["id"], {"is_radio": True})
        rows = journal_double.log_entries.call_args[0][0]
        assert rows[0]["before_value"] == {"is_radio": False}
        assert rows[0]["after_value"] == {"is_radio": True}

    async def test_effective_is_radio_is_refused_by_name_and_nothing_is_read(self, async_client, journal_double):
        client = _dispatcharr([MANUAL])
        response = await self._patch(async_client, client, MANUAL["id"], {"effective_is_radio": True})
        assert response.status_code == 422, response.text
        assert "effective_is_radio" in response.json()["detail"]
        client.get_channel.assert_not_called()
        client.update_channel.assert_not_called()

    @pytest.mark.parametrize("version", ["0.28.2", "0.31.4"])
    async def test_older_dispatcharr_is_refused_and_nothing_is_sent(self, async_client, journal_double, version):
        client = _dispatcharr([MANUAL], version=version)
        response = await self._patch(async_client, client, MANUAL["id"], {"is_radio": True, "name": "X"})
        assert response.status_code == 409, response.text
        assert "0.32" in response.json()["detail"] and version in response.json()["detail"]
        client.update_channel.assert_not_called()

    async def test_unreadable_version_is_refused(self, async_client, journal_double):
        client = _dispatcharr([MANUAL], version_error=RuntimeError("timeout"))
        response = await self._patch(async_client, client, MANUAL["id"], {"is_radio": True})
        assert response.status_code == 409, response.text
        client.update_channel.assert_not_called()

    @pytest.mark.parametrize("value", ["true", 1, None])
    async def test_non_boolean_on_a_manual_channel_is_refused(self, async_client, journal_double, value):
        client = _dispatcharr([MANUAL])
        response = await self._patch(async_client, client, MANUAL["id"], {"is_radio": value})
        assert response.status_code == 422, response.text
        client.update_channel.assert_not_called()

    async def test_unrelated_edit_sends_no_flag_and_reads_no_version(self, async_client, journal_double):
        # Regression: an edit that does not touch the flag must not clear it.
        client = _dispatcharr([{**MANUAL, "is_radio": True, "effective_is_radio": True}])
        response = await self._patch(async_client, client, MANUAL["id"], {"name": "Renamed"})
        assert response.status_code == 200, response.text
        client.update_channel.assert_awaited_once_with(MANUAL["id"], {"name": "Renamed"})
        client.get_version.assert_not_called()


# ---------------------------------------------------------------------------
# Bulk commit (Edit Mode Apply All)
# ---------------------------------------------------------------------------


async def _commit_and_wait(async_client, body, *, max_polls=200):
    response = await async_client.post("/api/channels/bulk-commit", json=body)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    for _ in range(max_polls):
        await _asyncio.sleep(0)
        poll = await async_client.get(f"/api/channels/bulk-commit/{job_id}")
        assert poll.status_code == 200, poll.text
        payload = poll.json()
        if payload["status"] == "completed":
            return payload["result"]
        if payload["status"] == "failed":
            raise AssertionError(f"bulk-commit job {job_id} failed: {payload}")
    raise AssertionError(f"bulk-commit job {job_id} did not terminate")


@pytest.fixture
def _clear_jobs():
    from routers import channels as router_module

    router_module._BULK_COMMIT_JOBS.clear()
    yield
    router_module._BULK_COMMIT_JOBS.clear()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clear_jobs")
class TestBulkCommit:

    async def _commit(self, async_client, client, operations):
        with patch("routers.channels.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            return await _commit_and_wait(async_client, {"operations": operations, "continueOnError": True})

    async def test_unrelated_update_sends_no_flag(self, async_client):
        radio = {**MANUAL, "is_radio": True, "effective_is_radio": True}
        client = _dispatcharr([radio])
        result = await self._commit(async_client, client, [
            {"type": "updateChannel", "channelId": MANUAL["id"], "data": {"name": "Renamed"}},
        ])
        assert result["success"] is True, result
        client.update_channel.assert_awaited_once_with(MANUAL["id"], {"name": "Renamed"})
        client.get_version.assert_not_called()

    async def test_auto_created_channel_flag_goes_to_the_override(self, async_client):
        client = _dispatcharr([AUTO])
        result = await self._commit(async_client, client, [
            {"type": "updateChannel", "channelId": AUTO["id"], "data": {"is_radio": True}},
        ])
        assert result["success"] is True, result
        client.update_channel.assert_awaited_once_with(AUTO["id"], {"override": {"is_radio": True}})

    async def test_manual_channel_flag_is_sent_as_is(self, async_client):
        client = _dispatcharr([MANUAL])
        result = await self._commit(async_client, client, [
            {"type": "updateChannel", "channelId": MANUAL["id"], "data": {"is_radio": True}},
        ])
        assert result["success"] is True, result
        client.update_channel.assert_awaited_once_with(MANUAL["id"], {"is_radio": True})

    async def test_effective_is_radio_fails_the_operation_by_name(self, async_client):
        client = _dispatcharr([MANUAL])
        result = await self._commit(async_client, client, [
            {"type": "updateChannel", "channelId": MANUAL["id"], "data": {"effective_is_radio": True}},
        ])
        assert result["success"] is False
        assert "effective_is_radio" in result["errors"][0]["error"]
        client.update_channel.assert_not_called()

    async def test_older_dispatcharr_fails_the_operation_with_the_reason(self, async_client):
        client = _dispatcharr([MANUAL], version="0.30.0")
        result = await self._commit(async_client, client, [
            {"type": "updateChannel", "channelId": MANUAL["id"], "data": {"is_radio": True}},
        ])
        assert result["success"] is False
        assert "0.32" in result["errors"][0]["error"]
        client.update_channel.assert_not_called()


# ---------------------------------------------------------------------------
# Merges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestMerges:

    async def _merge(self, async_client, client, body):
        client.create_channel = AsyncMock(return_value={"id": 99, "name": body["target_name"]})
        client.delete_channel = AsyncMock()
        with patch("routers.channels.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            return await async_client.post("/api/channels/merge", json=body)

    async def test_merge_keeps_the_flag_when_a_source_is_radio(self, async_client):
        radio = {**MANUAL, "id": 1, "is_radio": True, "effective_is_radio": True, "streams": [5]}
        plain = {**MANUAL, "id": 2, "is_radio": False, "effective_is_radio": False, "streams": [6]}
        client = _dispatcharr([radio, plain, {"id": 99, "name": "M"}])
        response = await self._merge(async_client, client, {"source_channel_ids": [1, 2], "target_name": "M"})
        assert response.status_code == 200, response.text
        assert client.create_channel.await_args[0][0]["is_radio"] is True

    async def test_merge_of_an_auto_created_override_source_keeps_the_flag(self, async_client):
        auto = {**AUTO, "id": 1, "is_radio": False, "override": {"is_radio": True},
                "effective_is_radio": True, "streams": [5]}
        plain = {**MANUAL, "id": 2, "streams": [6]}
        client = _dispatcharr([auto, plain, {"id": 99, "name": "M"}])
        response = await self._merge(async_client, client, {"source_channel_ids": [1, 2], "target_name": "M"})
        assert response.status_code == 200, response.text
        assert client.create_channel.await_args[0][0]["is_radio"] is True

    async def test_merge_without_radio_sources_sends_no_flag(self, async_client):
        a = {**MANUAL, "id": 1, "streams": [5]}
        b = {**MANUAL, "id": 2, "streams": [6]}
        client = _dispatcharr([a, b, {"id": 99, "name": "M"}])
        response = await self._merge(async_client, client, {"source_channel_ids": [1, 2], "target_name": "M"})
        assert response.status_code == 200, response.text
        assert "is_radio" not in client.create_channel.await_args[0][0]

    async def test_bulk_merge_keeps_the_target_and_sends_no_flag(self, async_client):
        target = {**MANUAL, "id": 1, "is_radio": True, "effective_is_radio": True, "streams": [5]}
        source = {**MANUAL, "id": 2, "is_radio": False, "streams": [6]}
        client = _dispatcharr([target, source])
        client.delete_channel = AsyncMock()
        with patch("routers.channels.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            response = await async_client.post(
                "/api/channels/bulk-merge",
                json={"merges": [{"target_channel_id": 1, "source_channel_ids": [2]}]},
            )
        assert response.status_code == 200, response.text
        for call in client.update_channel.await_args_list:
            assert "is_radio" not in call[0][1] and "override" not in call[0][1]


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStreamRadio:

    async def _patch(self, async_client, client, stream_id, body, **kwargs):
        with patch("routers.streams.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            return await async_client.patch(f"/api/streams/{stream_id}/radio", json=body, **kwargs)

    async def test_custom_stream_is_changed_and_no_url_is_returned(self, async_client):
        client = _dispatcharr(streams=[{**CUSTOM_STREAM, "is_radio": False}])
        response = await self._patch(async_client, client, CUSTOM_STREAM["id"], {"is_radio": True})
        assert response.status_code == 200, response.text
        client.update_stream.assert_awaited_once_with(CUSTOM_STREAM["id"], {"is_radio": True})
        body = response.json()
        assert body["is_radio"] is True
        assert "url" not in body and "stream_hash" not in body

    async def test_provider_stream_is_refused_with_the_reason(self, async_client):
        client = _dispatcharr(streams=[PROVIDER_STREAM])
        response = await self._patch(async_client, client, PROVIDER_STREAM["id"], {"is_radio": True})
        assert response.status_code == 409, response.text
        assert "M3U refresh" in response.json()["detail"]
        client.update_stream.assert_not_called()

    async def test_other_fields_are_refused_by_name(self, async_client):
        client = _dispatcharr(streams=[CUSTOM_STREAM])
        response = await self._patch(
            async_client, client, CUSTOM_STREAM["id"], {"is_radio": True, "url": "http://x.invalid/", "name": "n"},
        )
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert "url" in detail and "name" in detail
        client.update_stream.assert_not_called()
        client.get_stream.assert_not_called()

    @pytest.mark.parametrize("value", ["true", 1, None])
    async def test_value_must_be_a_boolean(self, async_client, value):
        client = _dispatcharr(streams=[CUSTOM_STREAM])
        response = await self._patch(async_client, client, CUSTOM_STREAM["id"], {"is_radio": value})
        assert response.status_code == 422, response.text
        client.update_stream.assert_not_called()

    async def test_older_dispatcharr_is_refused(self, async_client):
        client = _dispatcharr(streams=[CUSTOM_STREAM], version="0.29.0")
        response = await self._patch(async_client, client, CUSTOM_STREAM["id"], {"is_radio": True})
        assert response.status_code == 409, response.text
        assert "0.32" in response.json()["detail"]
        client.update_stream.assert_not_called()

    async def test_support_route(self, async_client):
        client = _dispatcharr(version="0.31.0")
        with patch("routers.streams.get_client", return_value=client):
            response = await async_client.get("/api/streams/radio-support")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["radio"]["supported"] is False
        assert "0.32" in body["radio"]["reason"]
        assert "M3U refresh" in body["provider_stream_reason"]


# ---------------------------------------------------------------------------
# MCP sidecar, all three auth postures
# ---------------------------------------------------------------------------


@pytest.fixture
def sidecar(tmp_path):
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
            set_posture=lambda name: state.__setitem__("settings", AuthSettings(**POSTURES[name])),
        )


async def _patch_as_sidecar(async_client, credentials, path, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.patch(
        path,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "PATCH", path, body),
        },
    )


class TestTheMcpTable:

    def test_stream_radio_route_is_allow_listed(self):
        assert ("PATCH", "/api/streams/{stream_id}/radio") in MCP_ALLOWED_ROUTES

    def test_channel_patch_is_allow_listed(self):
        assert ("PATCH", "/api/channels/{channel_id}") in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_mark_an_auto_created_channel_as_radio(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr([AUTO])
        with patch("routers.channels.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            response = await _patch_as_sidecar(
                async_client, sidecar.credentials, f"/api/channels/{AUTO['id']}", {"is_radio": True},
            )
        assert response.status_code == 200, response.text
        client.update_channel.assert_awaited_once_with(AUTO["id"], {"override": {"is_radio": True}})

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_is_refused_effective_is_radio_by_name(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr([MANUAL])
        with patch("routers.channels.get_client", return_value=client):
            response = await _patch_as_sidecar(
                async_client, sidecar.credentials, f"/api/channels/{MANUAL['id']}",
                {"effective_is_radio": True},
            )
        assert response.status_code == 422, response.text
        assert "effective_is_radio" in response.json()["detail"]
        client.update_channel.assert_not_called()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_mark_a_custom_stream_as_radio(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr(streams=[{**CUSTOM_STREAM, "is_radio": False}])
        with patch("routers.streams.get_client", return_value=client), \
             patch("routers.channels.journal", _journal_double()):
            response = await _patch_as_sidecar(
                async_client, sidecar.credentials, f"/api/streams/{CUSTOM_STREAM['id']}/radio",
                {"is_radio": True},
            )
        assert response.status_code == 200, response.text
        client.update_stream.assert_awaited_once_with(CUSTOM_STREAM["id"], {"is_radio": True})

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_is_refused_other_stream_fields_by_name(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr(streams=[CUSTOM_STREAM])
        with patch("routers.streams.get_client", return_value=client):
            response = await _patch_as_sidecar(
                async_client, sidecar.credentials, f"/api/streams/{CUSTOM_STREAM['id']}/radio",
                {"is_radio": True, "url": "http://x.invalid/"},
            )
        assert response.status_code == 422, response.text
        assert "url" in response.json()["detail"]
        client.update_stream.assert_not_called()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_is_refused_a_provider_stream_with_the_reason(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr(streams=[PROVIDER_STREAM])
        with patch("routers.streams.get_client", return_value=client):
            response = await _patch_as_sidecar(
                async_client, sidecar.credentials, f"/api/streams/{PROVIDER_STREAM['id']}/radio",
                {"is_radio": True},
            )
        assert response.status_code == 409, response.text
        client.update_stream.assert_not_called()
