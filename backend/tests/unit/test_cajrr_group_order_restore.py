"""bead enhancedchannelmanager-cajrr: a restore re-applies the backup's group order.

Both restore paths (the YAML restore and the DBAS archive restore) carry
Dispatcharr's group rows as served, so a backup from 0.35+ holds each group's
``sort_order``. Groups restore by name and get new ids, so the order is sent
after the id remap, as the complete list, with groups only the destination has
placed last. A backup with no order data leaves the order alone. A destination
older than 0.35 gets a warning, not a silent no-op, and the restore stands.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from dbas.preflight import ImportPlan, PlanCategory
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger
from dbas.restore_orchestrator import ApplyContext, _importer_step_builders


def _row(gid, name, sort_order=None, min_number=None):
    return {"id": gid, "name": name, "sort_order": sort_order, "min_channel_number": min_number}


# Archive order: Kids (0), News (1), Sports (2); Movies unranked.
ARCHIVE = [
    _row(101, "Synth News", 1, 600.0),
    _row(102, "Synth Sports", 2, 100.0),
    _row(103, "Synth Kids", 0, 700.0),
    _row(104, "Synth Movies", None, 50.0),
]


class FakeDestination:
    """Destination Dispatcharr: News and Sports exist; Kids and Movies get created."""

    def __init__(self, version="0.35.1"):
        self.version = version
        self.groups = [_row(7, "Synth Sports", None, 100.0), _row(8, "Synth News", None, 600.0), _row(9, "Synth Local", None, 10.0)]
        self.next_id = 20
        self.client = MagicMock()
        self.client.get_version = AsyncMock(side_effect=self._version)
        self.client.get_channel_groups = AsyncMock(side_effect=lambda: [dict(g) for g in self.groups])
        self.client.create_channel_group = AsyncMock(side_effect=self._create)
        self.client.reorder_channel_groups = AsyncMock(return_value=None)

    async def _version(self, **_kwargs):
        return {"version": self.version, "timestamp": None}

    async def _create(self, name):
        row = _row(self.next_id, name)
        self.next_id += 1
        self.groups.append(row)
        return dict(row)

    def sent(self):
        return [c.args[0] for c in self.client.reorder_channel_groups.await_args_list]


def _ids(dest):
    return {g["name"]: g["id"] for g in dest.groups}


# ---------------------------------------------------------------------------
# YAML restore
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestYamlRestore:

    async def _restore(self, dest, items):
        from routers.backup import _restore_channel_groups

        with patch("routers.backup.get_client", return_value=dest.client):
            return await _restore_channel_groups(items)

    async def test_the_archived_order_is_sent_by_name_with_destination_only_groups_last(self):
        dest = FakeDestination()
        result = await self._restore(dest, ARCHIVE)
        ids = _ids(dest)
        assert dest.sent() == [[
            ids["Synth Kids"], ids["Synth News"], ids["Synth Sports"], ids["Synth Movies"], ids["Synth Local"],
        ]]
        assert result["warnings"] == []

    async def test_a_backup_without_order_leaves_the_order_alone(self):
        dest = FakeDestination()
        result = await self._restore(dest, [{"id": g["id"], "name": g["name"]} for g in ARCHIVE])
        assert dest.sent() == []
        assert result["warnings"] == []

    async def test_an_older_destination_gets_a_warning_and_the_groups_still_restore(self):
        dest = FakeDestination(version="0.34.0")
        result = await self._restore(dest, ARCHIVE)
        assert dest.sent() == []
        assert {"Synth Kids", "Synth Movies"} <= set(_ids(dest))
        assert len(result["warnings"]) == 1
        assert "group order" in result["warnings"][0]
        assert "0.35" in result["warnings"][0]

    async def test_a_refused_reorder_is_a_warning_not_a_failure(self):
        dest = FakeDestination()
        request = httpx.Request("POST", "http://dispatcharr.example.invalid/api/channels/groups/reorder/")
        dest.client.reorder_channel_groups.side_effect = httpx.HTTPStatusError(
            "400", request=request, response=httpx.Response(400, request=request, json={"detail": "x"}),
        )
        result = await self._restore(dest, ARCHIVE)
        assert len(result["warnings"]) == 1
        assert "could not be applied" in result["warnings"][0]


# ---------------------------------------------------------------------------
# DBAS archive restore: the orchestrator's channel_groups step
# ---------------------------------------------------------------------------

async def _run_groups_step(dest, *, selected=True, is_dry_run=False, rows=ARCHIVE):
    plan = ImportPlan(
        manifest={"schema_version": 1},
        categories=[PlanCategory(entity_type=EntityType.CHANNEL_GROUP, entities=list(rows), selected=selected)],
    )
    ctx = ApplyContext(
        plan=plan, client=dest.client, report=RestoreReport(is_dry_run=is_dry_run),
        ledger=RollbackLedger(restore_id="t"), remap=IdRemapTable(), is_dry_run=is_dry_run,
    )
    await _importer_step_builders()["channel_groups"](ctx)
    return ctx


@pytest.mark.asyncio
class TestDbasRestore:

    async def test_the_archived_order_is_sent_through_the_id_remap(self):
        dest = FakeDestination()
        ctx = await _run_groups_step(dest)
        resolve = lambda src: ctx.remap.resolve(EntityType.CHANNEL_GROUP, src)  # noqa: E731
        assert dest.sent() == [[resolve(103), resolve(101), resolve(102), resolve(104), 9]]
        assert not any("group order" in n for n in ctx.report.notes)

    async def test_a_dry_run_sends_nothing(self):
        dest = FakeDestination()
        await _run_groups_step(dest, is_dry_run=True)
        assert dest.sent() == []

    async def test_a_deselected_category_sends_nothing(self):
        dest = FakeDestination()
        await _run_groups_step(dest, selected=False)
        assert dest.sent() == []

    async def test_an_archive_without_order_leaves_the_order_alone(self):
        dest = FakeDestination()
        await _run_groups_step(dest, rows=[{"id": g["id"], "name": g["name"]} for g in ARCHIVE])
        assert dest.sent() == []

    async def test_an_older_destination_gets_a_report_note(self):
        dest = FakeDestination(version="0.33.0")
        ctx = await _run_groups_step(dest)
        assert dest.sent() == []
        assert any("group order" in n and "0.35" in n for n in ctx.report.notes)
