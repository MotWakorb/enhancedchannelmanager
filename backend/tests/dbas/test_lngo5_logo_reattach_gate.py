"""The restore's logo reattach pass needs CHANNEL as well as LOGO (bead ``…-lngo5``).

The pass operates on channels: it resolves each archived channel through the
CHANNEL remap and splits them into created / existing / preserved. With CHANNEL
deselected the channels importer populates neither the remap nor the
created-id set, so every archived channel would be classified against an empty
remap. Under the default PRESERVE that names up to 50 of them to the operator as
"existing channels left untouched" on a destination that may have none of them.

No shipping caller produces this selection today (every restore plan category
defaults to ``selected=True`` and neither restore endpoint exposes per-category
selection), so the gate is pinned at the STEP, the same way the sync path's
copy of it is pinned in ``tests/tasks/test_dbas_sync_engine.py``
(``test_logo_binding_pass_needs_both_categories``).

Layer: the restore registry's real LOGO step, with the logos importer and the
reattach pass stubbed.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from dbas.preflight import ImportPlan, PlanCategory
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
)


def _context(*, channel_selected: bool, logo_selected: bool):
    from dbas.restore_orchestrator import ApplyContext

    plan = ImportPlan(
        manifest={"schema_version": 1},
        categories=[
            PlanCategory(
                entity_type=EntityType.CHANNEL,
                entities=[{"id": 90001, "name": "Archived Channel", "logo_id": 90002}],
                selected=channel_selected,
            ),
            PlanCategory(
                entity_type=EntityType.LOGO,
                entities=[{"id": 90002, "name": "Archived Logo"}],
                selected=logo_selected,
            ),
        ],
    )
    return ApplyContext(
        plan=plan,
        client=AsyncMock(),
        report=RestoreReport(is_dry_run=False),
        ledger=RollbackLedger(restore_id="test"),
        remap=IdRemapTable(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("registry", ["apply", "dry_run"])
@pytest.mark.parametrize(
    "channel_selected, logo_selected, should_run",
    [(True, True, True), (False, True, False), (True, False, False)],
)
async def test_logo_reattach_runs_only_with_channels_and_logos_selected(
    registry, channel_selected, logo_selected, should_run
):
    from dbas import restore_orchestrator as orchestrator

    with patch(
        "dbas.importers.logos.import_logos", new=AsyncMock(return_value=None)
    ), patch(
        "dbas.channel_reattach.reattach_channel_logos", new=AsyncMock(return_value=0)
    ) as reattach:
        steps = (
            orchestrator.default_importer_steps()
            if registry == "apply"
            else orchestrator.dry_run_importer_steps()
        )
        step = next(s for s in steps if s.entity_type == EntityType.LOGO)
        ctx = _context(channel_selected=channel_selected, logo_selected=logo_selected)
        await step.importer(ctx)

    assert reattach.await_count == (1 if should_run else 0)


@pytest.mark.asyncio
async def test_channels_deselected_names_no_channel_as_left_untouched():
    """The bead's symptom, through the real pass: nothing in the logo split."""
    from dbas import restore_orchestrator as orchestrator

    with patch(
        "dbas.importers.logos.import_logos", new=AsyncMock(return_value=None)
    ):
        step = next(
            s for s in orchestrator.default_importer_steps()
            if s.entity_type == EntityType.LOGO
        )
        ctx = _context(channel_selected=False, logo_selected=True)
        await step.importer(ctx)

    pop = ctx.report.logo_reattach
    assert pop.preserved_channels == 0
    assert pop.preserved_channels_named == []
    assert ctx.report.logo_misses == 0
