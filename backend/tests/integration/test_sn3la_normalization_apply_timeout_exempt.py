"""A normalization apply-to-channels execute is not cut off by the request
timeout (bead enhancedchannelmanager-sn3la).

``POST /api/normalization/apply-to-channels?dry_run=false`` renames and merges
channels in Dispatcharr one by one inside the request. The request-timeout
middleware in main.py cancels a handler that runs past its budget (30 s by
default), so a large apply was stopped part-way: some channels were renamed or
merged and the rest were not, its audit summary was never written, and the
caller got a 504.

The execute is now exempt, as the pipeline rollback and planned-run commit
are. A dry run of the same route only reads, so it stays on the budget: the
exemption depends on the ``dry_run`` query parameter, read the way FastAPI
reads it for the handler.

These tests send real requests through the full ASGI app with the budget
shortened to 0.2 s and a fake Dispatcharr client whose writes take three
budgets in all.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import QueryParams

ROUTE = "/api/normalization/apply-to-channels"

#: The shortened budget, and how long each fake rename takes. Three renames
#: take 0.45 s, more than twice the budget; no single one exceeds it.
BUDGET = 0.2
WRITE_SECONDS = 0.15
CHANNEL_IDS = [1, 2, 3]

#: Spellings FastAPI reads as False for a ``bool`` query parameter.
FALSE_SPELLINGS = ["false", "False", "FALSE", "0", "no", "off", "f", "n"]


@pytest.fixture
def short_budget(monkeypatch):
    import main as main_module

    monkeypatch.setattr(main_module, "_REQUEST_TIMEOUT_SECONDS", BUDGET)


def _slow_client():
    """Three channels to rename, each rename taking WRITE_SECONDS."""
    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [
            {"id": channel_id, "name": f"Channel {channel_id} RAW", "channel_group_id": 5}
            for channel_id in CHANNEL_IDS
        ],
        "next": None,
    }
    client.get_channel_groups.return_value = []

    async def update_channel(channel_id, payload):
        await asyncio.sleep(WRITE_SECONDS)
        return {"id": channel_id, **payload}

    client.update_channel.side_effect = update_channel
    return client


def _engine():
    engine = MagicMock()

    def normalize(name):
        result = MagicMock()
        result.normalized = name.replace(" RAW", "")
        return result

    engine.normalize.side_effect = normalize
    return engine


def _rename_all():
    return {"actions": [{"channel_id": channel_id, "action": "rename"} for channel_id in CHANNEL_IDS]}


async def _post(async_client, query: str, client):
    with patch("routers.normalization.get_client", return_value=client), \
         patch("normalization_engine.get_normalization_engine", return_value=_engine()), \
         patch("routers.normalization.journal", MagicMock()):
        return await async_client.post(f"{ROUTE}?{query}", json=_rename_all())


class TestASlowExecuteFinishes:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spelling", FALSE_SPELLINGS)
    async def test_every_write_lands_instead_of_a_504(self, async_client, short_budget, spelling):
        client = _slow_client()

        response = await _post(async_client, f"dry_run={spelling}", client)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["dry_run"] is False
        assert [row["channel_id"] for row in body["renamed"]] == CHANNEL_IDS
        assert client.update_channel.await_count == len(CHANNEL_IDS)

    @pytest.mark.asyncio
    async def test_the_last_dry_run_value_decides_as_it_does_for_the_handler(
        self, async_client, short_budget,
    ):
        client = _slow_client()

        response = await _post(async_client, "dry_run=true&dry_run=false", client)

        assert response.status_code == 200, response.text
        assert response.json()["dry_run"] is False
        assert client.update_channel.await_count == len(CHANNEL_IDS)


class TestADryRunStaysOnTheBudget:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["dry_run=true", "dry_run=1", "", "dry_run=false&dry_run=true"])
    async def test_a_slow_dry_run_gets_a_504(self, async_client, short_budget, query):
        async def slow_diff(client, engine):
            await asyncio.sleep(3 * BUDGET)
            return []

        with patch("routers.normalization._build_apply_diff", slow_diff), \
             patch("routers.normalization.get_client", return_value=_slow_client()), \
             patch("normalization_engine.get_normalization_engine", return_value=_engine()):
            response = await async_client.post(f"{ROUTE}?{query}")

        assert response.status_code == 504, response.text


class TestTheExemptionIsNarrow:

    @pytest.mark.parametrize("spelling", FALSE_SPELLINGS)
    def test_an_execute_is_exempt(self, spelling):
        from main import _is_timeout_exempt

        assert _is_timeout_exempt("POST", ROUTE, QueryParams(f"dry_run={spelling}"))

    @pytest.mark.parametrize("method,path,query", [
        # The dry run, by default or by any true spelling, and a value
        # FastAPI refuses (the handler never runs; 422).
        ("POST", ROUTE, ""),
        ("POST", ROUTE, "dry_run=true"),
        ("POST", ROUTE, "dry_run=1"),
        ("POST", ROUTE, "dry_run=yes"),
        ("POST", ROUTE, "dry_run=maybe"),
        ("POST", ROUTE, "dry_run="),
        ("POST", ROUTE, "dryrun=false"),
        # Other methods and paths, even with the same query.
        ("GET", ROUTE, "dry_run=false"),
        ("POST", ROUTE + "/extra", "dry_run=false"),
        ("POST", "/api/normalization/test", "dry_run=false"),
        ("POST", "/api/normalization/rules", "dry_run=false"),
        ("POST", "/api/channels/apply-to-channels", "dry_run=false"),
    ])
    def test_nothing_else_is_exempt(self, method, path, query):
        from main import _is_timeout_exempt

        assert not _is_timeout_exempt(method, path, QueryParams(query))

    def test_the_existing_exemptions_still_hold(self):
        from main import _is_timeout_exempt

        assert _is_timeout_exempt("GET", "/api/tasks/x/status")
        assert _is_timeout_exempt("POST", "/api/channel-pipeline/run/commit")
        assert _is_timeout_exempt("POST", "/api/auto-creation/executions/12/rollback")
        assert not _is_timeout_exempt("GET", "/api/channels")
        assert not _is_timeout_exempt("POST", ROUTE)


class TestTheHttpsSubprocess:
    """The HTTPS subprocess forwards this route to main (bead hjtln.28). Its
    own timeout middleware sits outside the forwarding proxy, so without the
    exemption it cut a forwarded execute off while main went on writing."""

    @pytest.mark.asyncio
    async def test_a_slow_forwarded_execute_is_relayed_not_cut_off(self, async_client, short_budget):
        upstream = MagicMock(status_code=200, content=b'{"dry_run":false}',
                             headers={"content-type": "application/json"})
        forwarded = []

        async def slow_main(method, url, content=None, headers=None):
            forwarded.append((method, url))
            await asyncio.sleep(3 * BUDGET)
            return upstream

        client = MagicMock()
        client.request = slow_main
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("tls.https_server.is_https_subprocess", return_value=True), \
             patch("config.get_http_port", return_value=6100), \
             patch("tls.subprocess_proxy.httpx.AsyncClient", MagicMock(return_value=ctx)):
            response = await async_client.post(f"{ROUTE}?dry_run=false", json=_rename_all())

        assert response.status_code == 200, response.text
        assert response.json() == {"dry_run": False}
        assert forwarded == [("POST", f"http://127.0.0.1:6100{ROUTE}?dry_run=false")]
