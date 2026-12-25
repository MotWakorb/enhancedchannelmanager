"""
Unit tests for M3U endpoints.

Tests: 26 M3U endpoints covering account CRUD, refresh, filters,
       profiles, group settings, and server groups.
Mocks: get_client() to isolate from Dispatcharr.
"""
import httpx
import pytest
from unittest.mock import AsyncMock, patch

from config import MCPApiKeyStorageError
from tests.conftest import closing_create_task_mock


def _upstream_404(method="GET", path="http://disp/api/m3u/accounts/999/"):
    """Build an httpx.HTTPStatusError mirroring a Dispatcharr 404 (raise_for_status)."""
    request = httpx.Request(method, path)
    response = httpx.Response(404, request=request, text='{"detail": "Not found."}')
    return httpx.HTTPStatusError("404 Client Error", request=request, response=response)


class TestGetM3UAccount:
    """Tests for GET /api/m3u/accounts/{account_id}."""

    @pytest.mark.asyncio
    async def test_returns_account(self, async_client):
        """Returns an M3U account."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "IPTV"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/1")

        assert response.status_code == 200
        mock_client.get_m3u_account.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_missing_account_returns_404_not_500(self, async_client):
        """A missing account id surfaces upstream 404 as 404, not 500 (bd-lq38l.4)."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = _upstream_404()

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/999")

        assert response.status_code == 404
        assert "Not found" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_genuine_server_error_still_500(self, async_client):
        """A non-upstream error stays a 500 (bd-lq38l.4)."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = RuntimeError("boom")

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/1")

        assert response.status_code == 500


class TestCreateM3UAccount:
    """Tests for POST /api/m3u/accounts."""

    @pytest.mark.asyncio
    async def test_creates_account(self, async_client):
        """Creates an M3U account."""
        mock_client = AsyncMock()
        mock_client.create_m3u_account.return_value = {"id": 3, "name": "New M3U"}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.post("/api/m3u/accounts", json={
                "name": "New M3U",
                "url": "http://example.com/m3u",
            })

        assert response.status_code == 200
        assert response.json()["name"] == "New M3U"

    @pytest.mark.asyncio
    async def test_standard_account_url_persisted_as_server_url(self, async_client):
        """url field is normalized to server_url before forwarding to Dispatcharr.

        The MCP create_m3u_account tool sends {name, url, server_type} but
        Dispatcharr expects server_url.  The router must promote url → server_url
        so the playlist URL round-trips correctly (bd-znc76.4).
        """
        mock_client = AsyncMock()
        mock_client.create_m3u_account.return_value = {
            "id": 7,
            "name": "StandardProvider",
            "server_url": "https://example.com/playlist.m3u8",
        }

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.post("/api/m3u/accounts", json={
                "name": "StandardProvider",
                "url": "https://example.com/playlist.m3u8",
                "server_type": "standard",
            })

        assert response.status_code == 200
        # The payload forwarded to Dispatcharr must use server_url, not url
        called_data = mock_client.create_m3u_account.call_args[0][0]
        assert called_data.get("server_url") == "https://example.com/playlist.m3u8", (
            f"Expected server_url in forwarded payload; got: {called_data!r}"
        )
        assert "url" not in called_data, (
            f"'url' key must be promoted to 'server_url'; got: {called_data!r}"
        )

    @pytest.mark.asyncio
    async def test_server_url_not_overwritten_if_already_present(self, async_client):
        """When the caller already provides server_url, it is not overwritten."""
        mock_client = AsyncMock()
        mock_client.create_m3u_account.return_value = {
            "id": 8,
            "name": "XtreamProvider",
            "server_url": "https://xtream.example.com",
        }

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.post("/api/m3u/accounts", json={
                "name": "XtreamProvider",
                "server_url": "https://xtream.example.com",
                "server_type": "xtream",
            })

        assert response.status_code == 200
        called_data = mock_client.create_m3u_account.call_args[0][0]
        assert called_data.get("server_url") == "https://xtream.example.com"


class TestUpdateM3UAccount:
    """Tests for PUT /api/m3u/accounts/{account_id}."""

    @pytest.mark.asyncio
    async def test_updates_account(self, async_client):
        """Updates an M3U account (full replace)."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "Old"}
        mock_client.update_m3u_account.return_value = {"id": 1, "name": "New"}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.put("/api/m3u/accounts/1", json={
                "name": "New",
            })

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_missing_account_returns_404_not_500(self, async_client):
        """Updating a nonexistent account surfaces upstream 404 as 404, not 500
        (bd-lq38l.4). The before-state get_m3u_account raises 404."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = _upstream_404()

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.put("/api/m3u/accounts/999", json={"name": "New"})

        assert response.status_code == 404
        assert "Not found" in response.json()["detail"]


class TestPatchM3UAccount:
    """Tests for PATCH /api/m3u/accounts/{account_id}."""

    @pytest.mark.asyncio
    async def test_patches_account(self, async_client):
        """Patches an M3U account (partial update)."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "Original"}
        mock_client.patch_m3u_account.return_value = {"id": 1, "name": "Original", "enabled": False}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.patch("/api/m3u/accounts/1", json={
                "enabled": False,
            })

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_missing_account_returns_404_not_500(self, async_client):
        """Patching a nonexistent account surfaces upstream 404 as 404, not 500
        (bd-lq38l.4)."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = _upstream_404()

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.patch("/api/m3u/accounts/999", json={"enabled": False})

        assert response.status_code == 404
        assert "Not found" in response.json()["detail"]


class TestDeleteM3UAccount:
    """Tests for DELETE /api/m3u/accounts/{account_id}."""

    @pytest.mark.asyncio
    async def test_deletes_account(self, async_client):
        """Deletes an M3U account."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 1, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/1")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_skips_shared_groups(self, async_client):
        """Does not delete channel groups referenced by other M3U accounts."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {
            "id": 1, "name": "IPTV-1",
            "channel_groups": [
                {"channel_group": 10},  # shared with account 2
                {"channel_group": 20},  # orphaned
            ],
        }
        mock_client.get_m3u_accounts.return_value = [
            {"id": 1, "name": "IPTV-1", "channel_groups": [{"channel_group": 10}, {"channel_group": 20}]},
            {"id": 2, "name": "IPTV-2", "channel_groups": [{"channel_group": 10}]},
        ]
        mock_client.delete_m3u_account.return_value = None
        mock_client.delete_channel_group.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/1")

        assert response.status_code == 200
        data = response.json()
        # Group 20 is orphaned → deleted; Group 10 is shared → skipped
        assert 20 in data["deleted_groups"]
        assert 10 in data["skipped_groups"]
        assert 10 not in data["deleted_groups"]
        # Only group 20 should have been deleted
        mock_client.delete_channel_group.assert_called_once_with(20)

    @pytest.mark.asyncio
    async def test_cleans_up_linked_accounts(self, async_client):
        """Removes deleted account from linked_m3u_accounts in settings."""
        from config import DispatcharrSettings
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 2, "name": "IPTV-2"}
        mock_client.get_m3u_accounts.return_value = [{"id": 2, "name": "IPTV-2", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        mock_settings = DispatcharrSettings(
            url="http://test", username="test",
            linked_m3u_accounts=[[1, 2, 3], [4, 5]],
        )
        saved = {}
        def fake_save(s):
            saved["settings"] = s

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"), \
             patch("routers.m3u.get_settings", return_value=mock_settings), \
             patch("routers.m3u.save_settings", side_effect=fake_save):
            response = await async_client.delete("/api/m3u/accounts/2")

        assert response.status_code == 200
        # Account 2 removed from link group [1, 2, 3] → [1, 3]; [4, 5] untouched
        assert saved["settings"].linked_m3u_accounts == [[1, 3], [4, 5]]

    @pytest.mark.asyncio
    async def test_linked_account_storage_failure_returns_partial_delete_result(
        self, async_client
    ):
        from config import DispatcharrSettings

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 2, "name": "IPTV-2"}
        mock_client.get_m3u_accounts.return_value = [
            {"id": 2, "name": "IPTV-2", "channel_groups": []}
        ]
        mock_settings = DispatcharrSettings(linked_m3u_accounts=[[1, 2, 3]])
        secret = "mcp-secret-that-must-not-escape"
        resolved_path = "/resolved/private/ecm-mcp/api-key"

        with patch("routers.m3u.get_client", return_value=mock_client), patch(
            "routers.m3u.journal.log_entry"
        ) as log_entry, patch(
            "routers.m3u.get_settings", return_value=mock_settings
        ), patch(
            "routers.m3u.save_settings",
            side_effect=MCPApiKeyStorageError(
                f"untrusted authority {resolved_path} {secret}"
            ),
        ):
            response = await async_client.delete("/api/m3u/accounts/2")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "deleted_with_cleanup_warning"
        assert body["account_deleted"] is True
        assert body["linked_settings_cleanup"] == "failed"
        assert "must not be retried" in body["message"].lower()
        assert secret not in response.text
        assert resolved_path not in response.text
        mock_client.delete_m3u_account.assert_awaited_once_with(2)
        assert mock_settings.linked_m3u_accounts == [[1, 2, 3]]
        log_entry.assert_called_once()
        journal_after = log_entry.call_args.kwargs["after_value"]
        assert journal_after["account_deleted"] is True
        assert journal_after["linked_settings_cleanup"] == "failed"

    @pytest.mark.asyncio
    async def test_linked_account_write_failure_returns_partial_delete_result(
        self, async_client
    ):
        from config import DispatcharrSettings

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 2, "name": "IPTV-2"}
        mock_client.get_m3u_accounts.return_value = [
            {"id": 2, "name": "IPTV-2", "channel_groups": []}
        ]
        mock_settings = DispatcharrSettings(linked_m3u_accounts=[[1, 2, 3]])
        secret = "write-failure-detail-that-must-not-escape"

        with patch("routers.m3u.get_client", return_value=mock_client), patch(
            "routers.m3u.journal.log_entry"
        ) as log_entry, patch(
            "routers.m3u.get_settings", return_value=mock_settings
        ), patch(
            "routers.m3u.save_settings", side_effect=OSError(secret)
        ):
            response = await async_client.delete("/api/m3u/accounts/2")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "deleted_with_cleanup_warning"
        assert body["account_deleted"] is True
        assert body["linked_settings_cleanup"] == "failed"
        assert "must not be retried" in body["message"].lower()
        assert secret not in response.text
        mock_client.delete_m3u_account.assert_awaited_once_with(2)
        assert mock_settings.linked_m3u_accounts == [[1, 2, 3]]
        journal_after = log_entry.call_args.kwargs["after_value"]
        assert journal_after["account_deleted"] is True
        assert journal_after["linked_settings_cleanup"] == "failed"

    @pytest.mark.asyncio
    async def test_missing_account_returns_404_not_500(self, async_client):
        """Deleting a nonexistent account surfaces upstream 404 as 404, not 500
        (bd-lq38l.4). The before-state get_m3u_account raises 404."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = _upstream_404()

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/999")

        assert response.status_code == 404
        assert "Not found" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_deletes_all_snapshots_of_deleted_account(self, async_client, test_session):
        """Bead qbd8j: Database Cleanup always keeps an account's newest
        snapshot, so it never ages out. Deleting the account must remove every
        one of its snapshots, newest included, and leave other accounts' alone."""
        from datetime import datetime, timedelta
        from models import M3USnapshot

        now = datetime.utcnow()
        for account_id, age_days in ((5, 200), (5, 3), (6, 200), (6, 1)):
            test_session.add(M3USnapshot(
                m3u_account_id=account_id,
                snapshot_time=now - timedelta(days=age_days),
                total_streams=1,
            ))
        test_session.commit()

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 5, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 5, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/5")

        assert response.status_code == 200
        test_session.expire_all()
        remaining = sorted(
            r.m3u_account_id for r in test_session.query(M3USnapshot).all()
        )
        assert remaining == [6, 6]

    @pytest.mark.asyncio
    async def test_deletes_the_baseline_marker_of_deleted_account(self, async_client, test_session):
        """Bead eq3sx: the marker says ECM has captured this account before.
        Left behind, a later account reusing the id would have its first
        listing treated as a lost baseline and not logged."""
        from datetime import datetime
        from models import M3UAccountBaseline

        for account_id in (5, 6):
            test_session.add(M3UAccountBaseline(
                m3u_account_id=account_id, first_captured_at=datetime.utcnow(),
            ))
        test_session.commit()

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 5, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 5, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/5")

        assert response.status_code == 200
        test_session.expire_all()
        assert [r.m3u_account_id for r in test_session.query(M3UAccountBaseline).all()] == [6]

    @pytest.mark.asyncio
    async def test_deletes_the_change_rows_of_deleted_account(self, async_client, test_session):
        """Bead s9k0z: the account's M3U change-log rows go with it; another
        account's rows stay."""
        from datetime import datetime
        from models import M3UChangeLog

        for account_id in (5, 5, 6):
            test_session.add(M3UChangeLog(
                m3u_account_id=account_id, change_time=datetime.utcnow(),
                change_type="group_added", group_name="Sports", count=1,
            ))
        test_session.commit()

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 5, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 5, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/5")

        assert response.status_code == 200
        test_session.expire_all()
        assert [r.m3u_account_id for r in test_session.query(M3UChangeLog).all()] == [6]

    @pytest.mark.asyncio
    async def test_snapshot_cleanup_failure_still_reports_delete(self, async_client):
        """The account is already gone upstream when snapshots are removed, so
        a database failure there is logged and the response still says
        deleted."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 5, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 5, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"), \
             patch("database.get_session", side_effect=RuntimeError("db down")):
            response = await async_client.delete("/api/m3u/accounts/5")

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"
        mock_client.delete_m3u_account.assert_awaited_once_with(5)

    @pytest.mark.asyncio
    async def test_failed_upstream_delete_keeps_snapshots(self, async_client, test_session):
        """If Dispatcharr refuses the delete, the account still exists, so its
        snapshots (its change-detection baseline) must stay."""
        from datetime import datetime
        from models import M3USnapshot

        test_session.add(M3USnapshot(
            m3u_account_id=5, snapshot_time=datetime.utcnow(), total_streams=1,
        ))
        test_session.commit()

        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 5, "name": "IPTV"}
        mock_client.get_m3u_accounts.return_value = [{"id": 5, "name": "IPTV", "channel_groups": []}]
        mock_client.delete_m3u_account.side_effect = _upstream_404(
            "DELETE", "http://disp/api/m3u/accounts/5/",
        )

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/accounts/5")

        assert response.status_code == 404
        test_session.expire_all()
        assert test_session.query(M3USnapshot).count() == 1


class TestRefreshAll:
    """Tests for POST /api/m3u/refresh."""

    @pytest.mark.asyncio
    async def test_refreshes_all(self, async_client):
        """Triggers refresh for all M3U accounts."""
        mock_client = AsyncMock()
        mock_client.refresh_all_m3u_accounts.return_value = {"status": "refreshing"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.post("/api/m3u/refresh")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_client_error(self, async_client):
        """Returns 500 on client error."""
        mock_client = AsyncMock()
        mock_client.refresh_all_m3u_accounts.side_effect = Exception("Timeout")

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.post("/api/m3u/refresh")

        assert response.status_code == 500


class TestRefreshSingle:
    """Tests for POST /api/m3u/refresh/{account_id}."""

    @pytest.mark.asyncio
    async def test_refreshes_account(self, async_client):
        """Triggers refresh for a single M3U account."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {
            "id": 1, "name": "IPTV", "updated_at": "2024-01-01",
        }
        mock_client.refresh_m3u_account.return_value = {"status": "refreshing"}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("asyncio.create_task", new=closing_create_task_mock()):
            response = await async_client.post("/api/m3u/refresh/1")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_missing_account_returns_404_not_500(self, async_client):
        """Refreshing a nonexistent account surfaces upstream 404 as 404, not 500
        (bd-lq38l.4). The initial get_m3u_account raises 404."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.side_effect = _upstream_404()

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.send_alert", new=AsyncMock()), \
             patch("asyncio.create_task"):
            response = await async_client.post("/api/m3u/refresh/999")

        assert response.status_code == 404
        assert "Not found" in response.json()["detail"]


class TestRefreshVOD:
    """Tests for POST /api/m3u/accounts/{account_id}/refresh-vod."""

    @pytest.mark.asyncio
    async def test_refreshes_vod(self, async_client):
        """Triggers VOD refresh for an account."""
        mock_client = AsyncMock()
        mock_client.refresh_m3u_vod.return_value = {"status": "refreshing"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.post("/api/m3u/accounts/1/refresh-vod")

        assert response.status_code == 200
        assert response.json() == {"status": "refreshing"}
        mock_client.refresh_m3u_vod.assert_called_once_with(1)


class TestGetFilters:
    """Tests for GET /api/m3u/accounts/{account_id}/filters."""

    @pytest.mark.asyncio
    async def test_returns_filters(self, async_client):
        """Returns filters for an account."""
        mock_client = AsyncMock()
        mock_client.get_m3u_filters.return_value = [{"id": 1, "name": "Sports"}]

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/1/filters")

        assert response.status_code == 200
        assert response.json() == [{"id": 1, "name": "Sports"}]
        mock_client.get_m3u_filters.assert_called_once_with(1)


class TestCreateFilter:
    """Tests for POST /api/m3u/accounts/{account_id}/filters."""

    @pytest.mark.asyncio
    async def test_creates_filter(self, async_client):
        """Creates a filter for an account."""
        mock_client = AsyncMock()
        mock_client.create_m3u_filter.return_value = {"id": 2, "name": "New Filter"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.post("/api/m3u/accounts/1/filters", json={
                "name": "New Filter",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 2, "name": "New Filter"}
        mock_client.create_m3u_filter.assert_called_once_with(1, {"name": "New Filter"})


class TestUpdateFilter:
    """Tests for PUT /api/m3u/accounts/{account_id}/filters/{filter_id}."""

    @pytest.mark.asyncio
    async def test_updates_filter(self, async_client):
        """Updates a filter."""
        mock_client = AsyncMock()
        mock_client.update_m3u_filter.return_value = {"id": 1, "name": "Updated"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.put("/api/m3u/accounts/1/filters/1", json={
                "name": "Updated",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "Updated"}
        mock_client.update_m3u_filter.assert_called_once_with(1, 1, {"name": "Updated"})


class TestDeleteFilter:
    """Tests for DELETE /api/m3u/accounts/{account_id}/filters/{filter_id}."""

    @pytest.mark.asyncio
    async def test_deletes_filter(self, async_client):
        """Deletes a filter."""
        mock_client = AsyncMock()
        mock_client.delete_m3u_filter.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.delete("/api/m3u/accounts/1/filters/1")

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"


class TestGetProfiles:
    """Tests for GET /api/m3u/accounts/{account_id}/profiles/."""

    @pytest.mark.asyncio
    async def test_returns_profiles(self, async_client):
        """Returns profiles for an account."""
        mock_client = AsyncMock()
        mock_client.get_m3u_profiles.return_value = [{"id": 1, "name": "Default"}]

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/1/profiles/")

        assert response.status_code == 200
        assert response.json() == [{"id": 1, "name": "Default"}]
        mock_client.get_m3u_profiles.assert_called_once_with(1)


class TestCreateProfile:
    """Tests for POST /api/m3u/accounts/{account_id}/profiles/."""

    @pytest.mark.asyncio
    async def test_creates_profile(self, async_client):
        """Creates a profile for an account."""
        mock_client = AsyncMock()
        mock_client.create_m3u_profile.return_value = {"id": 2, "name": "New Profile"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.post("/api/m3u/accounts/1/profiles/", json={
                "name": "New Profile",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 2, "name": "New Profile"}
        mock_client.create_m3u_profile.assert_called_once_with(1, {"name": "New Profile"})


class TestGetProfile:
    """Tests for GET /api/m3u/accounts/{account_id}/profiles/{profile_id}/."""

    @pytest.mark.asyncio
    async def test_returns_profile(self, async_client):
        """Returns a single profile."""
        mock_client = AsyncMock()
        mock_client.get_m3u_profile.return_value = {"id": 1, "name": "Default"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/accounts/1/profiles/1/")

        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "Default"}
        mock_client.get_m3u_profile.assert_called_once_with(1, 1)


class TestUpdateProfile:
    """Tests for PATCH /api/m3u/accounts/{account_id}/profiles/{profile_id}/."""

    @pytest.mark.asyncio
    async def test_updates_profile(self, async_client):
        """Updates a profile."""
        mock_client = AsyncMock()
        mock_client.update_m3u_profile.return_value = {"id": 1, "name": "Updated"}

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.patch("/api/m3u/accounts/1/profiles/1/", json={
                "name": "Updated",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "Updated"}
        mock_client.update_m3u_profile.assert_called_once_with(1, 1, {"name": "Updated"})


class TestDeleteProfile:
    """Tests for DELETE /api/m3u/accounts/{account_id}/profiles/{profile_id}/."""

    @pytest.mark.asyncio
    async def test_deletes_profile(self, async_client):
        """Deletes a profile."""
        mock_client = AsyncMock()
        mock_client.delete_m3u_profile.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.delete("/api/m3u/accounts/1/profiles/1/")

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"


class TestUpdateGroupSettings:
    """Tests for PATCH /api/m3u/accounts/{account_id}/group-settings."""

    @pytest.mark.asyncio
    async def test_updates_group_settings(self, async_client):
        """Updates M3U group settings and answers in ECM's own shape."""
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "IPTV", "channel_groups": []}
        mock_client.get_channel_groups.return_value = []
        mock_client.update_m3u_group_settings.return_value = {
            "message": "Group settings updated successfully", "id": 1, "server_groups": [],
        }

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.patch("/api/m3u/accounts/1/group-settings", json={
                "auto_channel_sync": True,
            })

        assert response.status_code == 200
        # Bead nlea5: only Dispatcharr's message is kept; its other keys are
        # dropped. GH #720 Part B (#9) adds the per-group profile-apply
        # summary (empty here: no group_settings with a selection were edited).
        assert response.json() == {
            "message": "Group settings updated successfully", "ecm_profile_apply": [],
            "journalRowsUnwritten": 0,  # always present since bead ftidn
        }
        mock_client.update_m3u_group_settings.assert_called_once_with(1, {"auto_channel_sync": True})


class TestGetServerGroups:
    """Tests for GET /api/m3u/server-groups."""

    @pytest.mark.asyncio
    async def test_returns_groups(self, async_client):
        """Returns server groups."""
        mock_client = AsyncMock()
        mock_client.get_server_groups.return_value = [{"id": 1, "name": "Sports"}]

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/server-groups")

        assert response.status_code == 200
        assert response.json() == [{"id": 1, "name": "Sports"}]
        mock_client.get_server_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_client_error(self, async_client):
        """Returns 500 on client error."""
        mock_client = AsyncMock()
        mock_client.get_server_groups.side_effect = Exception("Error")

        with patch("routers.m3u.get_client", return_value=mock_client):
            response = await async_client.get("/api/m3u/server-groups")

        assert response.status_code == 500


class TestCreateServerGroup:
    """Tests for POST /api/m3u/server-groups."""

    @pytest.mark.asyncio
    async def test_creates_group(self, async_client):
        """Creates a server group."""
        mock_client = AsyncMock()
        mock_client.create_server_group.return_value = {"id": 2, "name": "News"}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.post("/api/m3u/server-groups", json={
                "name": "News",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 2, "name": "News", "journalRowsUnwritten": 0}
        mock_client.create_server_group.assert_called_once_with({"name": "News"})


class TestUpdateServerGroup:
    """Tests for PATCH /api/m3u/server-groups/{group_id}."""

    @pytest.mark.asyncio
    async def test_updates_group(self, async_client):
        """Updates a server group."""
        mock_client = AsyncMock()
        mock_client.get_server_groups.return_value = [{"id": 1, "name": "Old"}]
        mock_client.update_server_group.return_value = {"id": 1, "name": "New"}

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.patch("/api/m3u/server-groups/1", json={
                "name": "New",
            })

        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "New", "journalRowsUnwritten": 0}
        mock_client.update_server_group.assert_called_once_with(1, {"name": "New"})


class TestDeleteServerGroup:
    """Tests for DELETE /api/m3u/server-groups/{group_id}."""

    @pytest.mark.asyncio
    async def test_deletes_group(self, async_client):
        """Deletes a server group."""
        mock_client = AsyncMock()
        mock_client.get_server_groups.return_value = [{"id": 1, "name": "Sports"}]
        mock_client.delete_server_group.return_value = None

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.delete("/api/m3u/server-groups/1")

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"
