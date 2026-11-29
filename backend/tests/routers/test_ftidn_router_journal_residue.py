"""Synchronous mutations tell their caller when the journal row was lost.

Bead ``enhancedchannelmanager-ftidn``. ``journal.log_entry`` reports a failed
write by returning ``None``; these endpoints used to drop that and answer a
plain ``200``. They now follow the established contract of
``journal_rows_for`` in ``routers/channels.py``: ``journalRowsUnwritten`` is
always present on the object response, ``0`` normally, and the change still
answers ``2xx`` because it landed. Bare upstream objects and envelopes keep
their shape and gain only that key.

Each case drives the real HTTP route with the module's ``journal`` patched,
once failing (``log_entry`` returns ``None``) and once healthy, and asserts the
response body rather than a helper.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import DispatcharrSettings


def _journal(fails: bool) -> MagicMock:
    journal = MagicMock()
    journal.log_entry.return_value = None if fails else object()
    return journal


def _m3u_client() -> AsyncMock:
    client = AsyncMock()
    client.create_m3u_account.return_value = {"id": 3, "name": "New M3U"}
    client.get_m3u_account.return_value = {"id": 1, "name": "IPTV", "channel_groups": []}
    client.get_m3u_accounts.return_value = [{"id": 1, "name": "IPTV", "channel_groups": []}]
    client.update_m3u_account.return_value = {"id": 1, "name": "New"}
    client.patch_m3u_account.return_value = {"id": 1, "name": "IPTV", "is_active": False}
    client.delete_m3u_account.return_value = None
    client.create_server_group.return_value = {"id": 2, "name": "News"}
    client.get_server_groups.return_value = [{"id": 1, "name": "Old"}]
    client.update_server_group.return_value = {"id": 1, "name": "New"}
    client.delete_server_group.return_value = None
    return client


def _epg_client() -> AsyncMock:
    client = AsyncMock()
    client.create_epg_source.return_value = {"id": 4, "name": "XMLTV"}
    client.get_epg_source.return_value = {"id": 1, "name": "XMLTV"}
    client.update_epg_source.return_value = {"id": 1, "name": "Renamed"}
    client.delete_epg_source.return_value = None
    client.add_sd_lineup.return_value = {"lineups": ["USA-NJ29486-X"]}
    client.delete_sd_lineup.return_value = {"lineups": []}
    client.update_channel.return_value = {"id": 7, "name": "ESPN", "epg_data_id": 42}
    return client


DISPATCHARR_BACKED = [
    ("m3u", "post", "/api/m3u/accounts", {"name": "New M3U", "url": "http://example.com/m3u"}),
    ("m3u", "put", "/api/m3u/accounts/1", {"name": "New"}),
    ("m3u", "patch", "/api/m3u/accounts/1", {"is_active": False}),
    ("m3u", "delete", "/api/m3u/accounts/1", None),
    ("m3u", "post", "/api/m3u/server-groups", {"name": "News"}),
    ("m3u", "patch", "/api/m3u/server-groups/1", {"name": "New"}),
    ("m3u", "delete", "/api/m3u/server-groups/1", None),
    ("epg", "post", "/api/epg/sources", {"name": "XMLTV", "source_type": "xmltv", "url": "http://example.com/epg.xml"}),
    ("epg", "patch", "/api/epg/sources/1", {"name": "Renamed"}),
    ("epg", "delete", "/api/epg/sources/1", None),
    ("epg", "post", "/api/epg/sources/1/sd-lineups", {"lineup": "USA-NJ29486-X"}),
    ("epg", "delete", "/api/epg/sources/1/sd-lineups", {"lineup": "USA-NJ29486-X"}),
    ("epg", "post", "/api/epg/channels/7/link", {"epg_data_id": 42}),
]


class TestDispatcharrBackedMutations:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fails", [True, False], ids=["journal-fails", "journal-ok"])
    @pytest.mark.parametrize(
        ("module", "method", "url", "body"), DISPATCHARR_BACKED,
        ids=[f"{m} {u}" for _mod, m, u, _b in DISPATCHARR_BACKED],
    )
    async def test_the_response_says_whether_the_row_was_written(
        self, async_client, module, method, url, body, fails,
    ):
        client = _m3u_client() if module == "m3u" else _epg_client()
        kwargs = {"json": body} if body is not None else {}
        with patch(f"routers.{module}.get_client", return_value=client), \
             patch(f"routers.{module}.journal", _journal(fails)):
            response = await async_client.request(method.upper(), url, **kwargs)

        assert response.status_code == 200, response.text
        assert response.json()["journalRowsUnwritten"] == (1 if fails else 0)


class TestEcmLocalMutations:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fails", [True, False])
    async def test_auto_creation_rule_lifecycle(self, async_client, fails):
        with patch("routers.channel_pipeline.journal", _journal(fails)):
            created = await async_client.post("/api/auto-creation/rules", json={
                "name": "Residue",
                "conditions": [{"type": "stream_name_contains", "value": "Sports"}],
                "actions": [{"type": "create_channel", "name_template": "{stream_name}"}],
            })
            rule_id = created.json()["id"]
            updated = await async_client.put(
                f"/api/auto-creation/rules/{rule_id}", json={"name": "Residue 2"},
            )
            duplicated = await async_client.post(f"/api/auto-creation/rules/{rule_id}/duplicate")
            deleted = await async_client.delete(f"/api/auto-creation/rules/{rule_id}")

        expected = 1 if fails else 0
        for response in (created, updated, duplicated, deleted):
            assert response.status_code == 200, response.text
            assert response.json()["journalRowsUnwritten"] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fails", [True, False])
    async def test_team_aliases(self, async_client, fails):
        with patch("routers.event_sync_aliases.get_settings", return_value=DispatcharrSettings()), \
             patch("routers.event_sync_aliases.save_settings"), \
             patch("routers.event_sync_aliases.journal", _journal(fails)):
            response = await async_client.put(
                "/api/event-sync/team-aliases",
                json={"groups": [{"terms": ["Spurs", "Tottenham Hotspur"]}]},
            )
        assert response.status_code == 200, response.text
        assert response.json()["journalRowsUnwritten"] == (1 if fails else 0)
        assert response.json()["groups"][0]["terms"] == ["Spurs", "Tottenham Hotspur"]


class TestNoOpExits:

    @pytest.mark.asyncio
    async def test_a_patch_that_changes_nothing_owes_no_row(self, async_client):
        client = _m3u_client()
        journal = _journal(True)
        with patch("routers.m3u.get_client", return_value=client), \
             patch("routers.m3u.journal", journal):
            response = await async_client.patch("/api/m3u/accounts/1", json={"refresh_interval": 6})
        assert response.status_code == 200
        assert response.json()["journalRowsUnwritten"] == 0
        journal.log_entry.assert_not_called()
