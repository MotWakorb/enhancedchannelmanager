"""Restore notes read as operator text, with display names (bead dyxdz).

Since bead kuul9 the restore summary shows every ``report.notes`` entry. Some
were written for a developer: "apply not confirmed (confirm_apply=False) ...",
"{n} {entity_type} row(s) could not be restored" with the raw enum value,
"rollback INCOMPLETE: 2 entity/entities ...", "(DEPENDENCY_UNRESOLVED)", the
pre-flight messages that print ``channel_group`` and an archive id, and a
rebind note pointing at the ``stream_reattach_details`` field. Each is pinned
here in its new wording; every category name comes from
``restore_contracts.entity_type_name``.
"""
import re
from unittest.mock import AsyncMock

import pytest

from dbas.preflight import ImportPlan, PlanCategory, run_preflight
from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
    entity_type_name,
)
from dbas.restore_orchestrator import ApplyContext, ImporterStep, run_restore

INTERNAL_MARKERS = re.compile(
    r"confirm_apply|row\(s\)|entity/entities|DEPENDENCY_UNRESOLVED|\bNOTE:|"
    r"stream_reattach_details|pre-flight|\bid=|\b[a-z]+_[a-z_]+\b"
)


def _plan(*categories):
    return ImportPlan(manifest={"schema_version": 1}, categories=list(categories))


def _cat(entity_type, entities):
    return PlanCategory(entity_type=entity_type, entities=entities, selected=True)


def _client(delete_error=None):
    client = AsyncMock()
    if delete_error is not None:
        client.delete_m3u_account = AsyncMock(side_effect=delete_error)
    return client


def _creating_step(entity_type, dest_id, defers=None):
    async def _importer(ctx: ApplyContext):
        ctx.report.category(entity_type).created += 1
        ctx.ledger.record_created(entity_type, dest_id, "x")
        return defers

    return ImporterStep(entity_type, _importer)


def _failing_step(entity_type, reason=FailureReason.VALIDATION_ERROR, count=1):
    async def _importer(ctx: ApplyContext):
        cat = ctx.report.category(entity_type)
        cat.failed += count
        for _ in range(count):
            cat.failure_details.append(FailureDetail(reason=reason, label="x", message="refused"))
        return None

    return ImporterStep(entity_type, _importer)


async def _run(steps, tmp_path, *, plan=None, confirm_apply=True, **kwargs):
    return await run_restore(
        plan=plan or _plan(_cat(EntityType.M3U_ACCOUNT, [{"id": 1, "name": "Prov"}])),
        client=kwargs.pop("client", None) or _client(),
        steps=steps,
        report=RestoreReport(is_dry_run=False),
        ledger=RollbackLedger(restore_id="dyxdz"),
        remap=IdRemapTable(),
        confirm_apply=confirm_apply,
        ledger_dir=tmp_path,
        **kwargs,
    )


def _assert_operator_text(note):
    assert not INTERNAL_MARKERS.search(note), note


def test_every_entity_type_has_a_display_name():
    for entity_type in EntityType:
        singular = entity_type_name(entity_type, 1)
        plural = entity_type_name(entity_type, 2)
        assert "_" not in singular and "_" not in plural
        assert singular != plural


@pytest.mark.parametrize(
    "entity_type,one,many",
    [
        (EntityType.M3U_ACCOUNT, "M3U account", "M3U accounts"),
        (EntityType.ALERT_METHOD, "alert method", "alert methods"),
        (EntityType.SETTINGS, "Dispatcharr setting", "Dispatcharr settings"),
        (EntityType.ECM_SETTINGS, "ECM setting", "ECM settings"),
        (EntityType.CHANNEL_GROUP, "channel group", "channel groups"),
    ],
)
def test_display_names(entity_type, one, many):
    assert entity_type_name(entity_type, 1) == one
    assert entity_type_name(entity_type, 0) == many
    assert entity_type_name(entity_type, 3) == many


@pytest.mark.asyncio
async def test_an_unconfirmed_apply_says_it_ran_as_a_preview(tmp_path):
    out = await _run([_creating_step(EntityType.M3U_ACCOUNT, 1)], tmp_path, confirm_apply=False)
    assert out.notes == [
        "The restore was not confirmed, so it ran as a preview: nothing was changed, "
        "and the counts show what it would do."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count,expected",
    [
        (1, "1 alert method could not be restored. The rest of the restore was applied "
            "and nothing was rolled back."),
        (2, "2 alert methods could not be restored. The rest of the restore was applied "
            "and nothing was rolled back."),
    ],
)
async def test_a_non_fatal_failure_names_the_category(tmp_path, count, expected):
    out = await _run(
        [_failing_step(EntityType.ALERT_METHOD, count=count)], tmp_path,
        non_fatal_categories=frozenset({EntityType.ALERT_METHOD}),
    )
    assert out.notes == [expected]


@pytest.mark.asyncio
async def test_a_rollback_names_where_it_stopped_and_what_it_removed(tmp_path):
    out = await _run(
        [_creating_step(EntityType.M3U_ACCOUNT, 901), _failing_step(EntityType.CHANNEL_GROUP)],
        tmp_path,
    )
    assert out.notes[:2] == [
        "The restore stopped at channel groups because one could not be restored, so "
        "ECM removed what this restore had created.",
        "1 item this restore created was removed.",
    ]
    for note in out.notes:
        _assert_operator_text(note)


@pytest.mark.asyncio
async def test_an_incomplete_rollback_says_what_is_left_to_remove(tmp_path):
    out = await _run(
        [
            _creating_step(EntityType.M3U_ACCOUNT, 901),
            _creating_step(EntityType.M3U_ACCOUNT, 902),
            _failing_step(EntityType.CHANNEL_GROUP),
        ],
        tmp_path,
        client=_client(delete_error=RuntimeError("down")),
    )
    assert (
        "2 items this restore created could not be removed. Remove them by hand in "
        "Dispatcharr."
    ) in out.notes


@pytest.mark.asyncio
async def test_settings_left_applied_and_a_missing_settings_key_read_as_operator_text(tmp_path):
    async def _settings(ctx: ApplyContext):
        cat = ctx.report.category(EntityType.SETTINGS)
        cat.updated += 1
        cat.failed += 1
        cat.failure_details.append(FailureDetail(
            reason=FailureReason.DEPENDENCY_UNRESOLVED, label="k", message="missing",
        ))
        return None

    out = await _run([ImporterStep(EntityType.SETTINGS, _settings)], tmp_path)
    assert (
        "1 Dispatcharr setting this restore changed was not undone: a settings change "
        "cannot be rolled back, so it stays as restored."
    ) in out.notes
    assert (
        "This restore failed because the backup has Dispatcharr settings this destination "
        "does not have, so retrying the same restore will fail the same way. Leave "
        "Dispatcharr settings out of the restore, or restore to a destination whose "
        "Dispatcharr version has those settings."
    ) in out.notes
    for note in out.notes:
        _assert_operator_text(note)


@pytest.mark.asyncio
async def test_the_deferred_group_settings_notes(tmp_path):
    async def _applied(*, deferred, client):
        return [{"m3u_account_id": 1}, {"m3u_account_id": 2}]

    async def _broken(*, deferred, client):
        raise RuntimeError("boom")

    step = _creating_step(EntityType.M3U_ACCOUNT, 1, defers=[{"m3u_account_id": 1}])
    out = await _run([step], tmp_path, deferred_apply_fn=_applied)
    assert "The group and auto channel sync settings were applied to 2 M3U accounts." in out.notes

    step = _creating_step(EntityType.M3U_ACCOUNT, 1, defers=[{"m3u_account_id": 1}])
    out = await _run([step], tmp_path, deferred_apply_fn=_broken)
    assert (
        "Applying the M3U accounts' group and auto channel sync settings failed; the "
        "restored items are intact. Check each restored M3U account's group settings."
    ) in out.notes


@pytest.mark.asyncio
async def test_a_failed_stream_rebind_reads_as_operator_text(tmp_path, monkeypatch):
    from dbas import placeholder_rebind

    async def _broken(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(placeholder_rebind, "rebind_placeholder_streams", _broken)
    plan = _plan(_cat(EntityType.CHANNEL, [{"id": 1, "name": "News"}]))
    out = await _run([_creating_step(EntityType.CHANNEL, 5)], tmp_path, plan=plan)
    assert (
        "Matching the restored channels to their provider streams failed. Check that "
        "each restored channel has a playable stream."
    ) in out.notes


def test_preflight_messages_use_display_names_and_no_ids():
    plan = _plan(
        _cat(EntityType.CHANNEL_GROUP, [{"id": 1, "name": "News"}, {"id": 2, "name": " news "}]),
        _cat(EntityType.CHANNEL, [{"id": 3, "name": "ESPN", "channel_group_id": 999}]),
    )
    messages = [problem.message for problem in run_preflight(plan).problems]
    assert messages == [
        "The backup has two channel groups named ' news '. Names must be unique among "
        "channel groups.",
        "Channel 'ESPN' refers to a channel group that is neither in the backup nor on "
        "this destination.",
    ]

    counted = run_preflight(_plan(_cat(EntityType.M3U_ACCOUNT, [{"id": 1, "name": "A"}])),
                            max_entities_per_category=0)
    assert [problem.message for problem in counted.problems] == [
        "The backup has 1 M3U account, more than the maximum of 0, so it looks malformed "
        "and was not restored.",
    ]


@pytest.mark.asyncio
async def test_the_rebind_note_does_not_name_a_report_field():
    from dbas.placeholder_rebind import rebind_placeholder_streams

    client = AsyncMock()
    client.get_m3u_accounts.return_value = []
    client.get_streams.return_value = {
        "results": [{"id": 500, "name": "US: News", "url": None, "m3u_account": 3}],
    }
    client.get_channels.return_value = {"results": [{"id": 201, "name": "News", "streams": [500]}]}
    report = RestoreReport(is_dry_run=False)
    ledger = RollbackLedger(restore_id="dyxdz")
    ledger.record_created(EntityType.STREAM, 500, "US: News")
    remap = IdRemapTable()
    remap.add(EntityType.STREAM, 7, 500)
    remap.add(EntityType.CHANNEL, 101, 201)

    await rebind_placeholder_streams(
        allow_fuzzy=True, client=client, report=report, ledger=ledger, remap=remap,
        archive_channels=[{"id": 101, "name": "News", "streams": [{"id": 7, "name": "US: News"}]}],
    )

    [note] = [n for n in report.notes if "real stream" in n]
    assert note.startswith(
        "1 channel(s) need a real stream attached, 1 of which have NO playable stream at "
        "all and cannot play. Attach a real stream to each channel the restore lists as "
        "needing one."
    )
