"""A refused webhook or ntfy destination skips its alert-method row, not the restore (bead lbkez).

The DBAS alert-method importer runs each row's ``validate_config``. Any failure
counted as a category failure, and ``alert_method`` is not a non-fatal
category, so one destination the outbound address policy now refuses (after a
switch to public_only, say) rolled the whole restore back.

The split:

* the destination check (``check_destination``: the outbound address policy
  and the DNS lookup behind it) depends on THIS install's mode and network, not
  on the row, so its failure skips the row with ``SkipReason.DESTINATION_REFUSED``
  and a note naming the method; the note never carries the host or an address;
* every other ``validate_config`` rule (``check_shape``: scheme, topic, token,
  header and timeout rules, the Discord host allowlist, the Telegram token
  shape) fails on any install, so the row is malformed and stays a failure.
"""
import re

import pytest

from dbas.importers.alert_methods import import_alert_methods
from dbas.restore_contracts import EntityType, FailureReason, RestoreReport, SkipReason
from models import AlertMethod
from security import ssrf
from security.ssrf import SSRFMode
from tests.conftest import patch_ssrf_dns

WEBHOOK = "https://discord.com/api/webhooks/" + "7070/" + "lbkez" + "token"
NTFY_HOST = "ntfy.lan.example.test"
HOOK_HOST = "hooks.lan.example.test"
LAN_IP = "192.168.1.20"
ADDRESS = re.compile(r"\d+\.\d+\.\d+\.\d+")


def _rows(ntfy_url=f"https://{NTFY_HOST}", hook_url=f"https://{HOOK_HOST}/in"):
    return [
        {"name": "Errors", "method_type": "discord", "enabled": True,
         "config": {"webhook_url": WEBHOOK}},
        {"name": "Email", "method_type": "smtp", "enabled": True,
         "config": {"to_emails": ["ops@example.test"]}},
        {"name": "Phone", "method_type": "ntfy", "enabled": True,
         "config": {"server_url": ntfy_url, "topic": "ecm-alerts"}},
        {"name": "Hook", "method_type": "webhook", "enabled": True,
         "config": {"webhook_url": hook_url}},
    ]


async def _import(rows, *, ips=(LAN_IP,), dry_run=False):
    report = RestoreReport(is_dry_run=dry_run)
    with patch_ssrf_dns(*ips):
        await import_alert_methods(
            archive_rows=rows, selected=True, report=report, is_dry_run=dry_run,
        )
    return report


def _names(session):
    session.expire_all()
    return {(row.method_type, row.name) for row in session.query(AlertMethod).all()}


def _assert_no_destination(text):
    words = set(re.findall(r"[\w.-]+", text))
    assert not words & {NTFY_HOST, HOOK_HOST}, text
    assert not ADDRESS.search(text), text


@pytest.mark.asyncio
async def test_a_refused_destination_is_skipped_and_the_others_restore(
    async_client, test_session, monkeypatch,
):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)

    report = await _import(_rows())

    assert _names(test_session) == {("discord", "Errors"), ("smtp", "Email")}
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.created, cat.skipped, cat.failed) == (2, 2, 0)
    assert cat.failure_details == []
    assert [(d.reason, d.label) for d in cat.skip_details] == [
        (SkipReason.DESTINATION_REFUSED, "ntfy alert method 'Phone'"),
        (SkipReason.DESTINATION_REFUSED, "webhook alert method 'Hook'"),
    ]
    assert report.notes == [
        "The ntfy alert method 'Phone' was not restored: its server URL is refused by "
        "the outbound address policy. Add it again under Settings > Notification "
        "Settings > Alert Methods once that address is allowed.",
        "The webhook alert method 'Hook' was not restored: its webhook URL is refused by "
        "the outbound address policy. Add it again under Settings > Notification "
        "Settings > Alert Methods once that address is allowed.",
    ]
    for note in report.notes:
        _assert_no_destination(note)


@pytest.mark.asyncio
async def test_the_preview_says_would(async_client, test_session, monkeypatch):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)

    report = await _import(_rows()[2:3], dry_run=True)

    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.would_create, cat.would_skip, cat.failed) == (0, 1, 0)
    assert report.notes[0].startswith("The ntfy alert method 'Phone' would not be restored:")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lan_friendly", "public_only"])
async def test_an_always_denied_address_is_skipped_in_every_mode(
    async_client, test_session, monkeypatch, mode,
):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode(mode))

    report = await _import(_rows(), ips=("169.254.169.254",))

    assert _names(test_session) == {("discord", "Errors"), ("smtp", "Email")}
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.skipped, cat.failed) == (2, 0)
    for note in report.notes:
        _assert_no_destination(note)


@pytest.mark.asyncio
async def test_a_host_that_does_not_resolve_is_skipped_with_its_own_note(
    async_client, test_session, monkeypatch,
):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)

    report = await _import(_rows()[2:3], ips=())

    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.skipped, cat.failed) == (1, 0)
    assert cat.skip_details[0].reason == SkipReason.DESTINATION_REFUSED
    assert report.notes == [
        "The ntfy alert method 'Phone' was not restored: its server host could not be "
        "resolved. Add it again under Settings > Notification Settings > Alert Methods "
        "once that address is allowed."
    ]


@pytest.mark.asyncio
async def test_an_allowed_destination_still_restores(async_client, test_session, monkeypatch):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)

    report = await _import(_rows())

    assert len(_names(test_session)) == 4
    assert report.category(EntityType.ALERT_METHOD).skipped == 0
    assert report.notes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        {"name": "Phone", "method_type": "ntfy",
         "config": {"server_url": "https://ntfy.example.test", "topic": "bad topic!"}},
        {"name": "Phone", "method_type": "ntfy",
         "config": {"server_url": "ftp://ntfy.example.test", "topic": "ecm"}},
        {"name": "Hook", "method_type": "webhook",
         "config": {"webhook_url": "gopher://hooks.example.test/in"}},
        {"name": "Hook", "method_type": "webhook",
         "config": {"webhook_url": "https://hooks.example.test/in", "timeout_seconds": "soon"}},
        {"name": "Evil", "method_type": "discord",
         "config": {"webhook_url": "https://evil.example.test/api/webhooks/1/x"}},
    ],
    ids=["ntfy-topic", "ntfy-scheme", "webhook-scheme", "webhook-timeout", "discord-host"],
)
async def test_a_malformed_row_is_still_a_failure(async_client, test_session, monkeypatch, row):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)

    report = await _import([dict(row, enabled=True)], ips=("93.184.216.34",))

    assert _names(test_session) == set()
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.failed, cat.skipped) == (1, 0)
    assert cat.failure_details[0].reason == FailureReason.VALIDATION_ERROR
    assert report.notes == []


@pytest.mark.asyncio
async def test_a_refused_row_does_not_roll_the_restore_back(
    async_client, test_session, monkeypatch, tmp_path,
):
    """The orchestrator rolls back on a failed category; a skip is not one."""
    from unittest.mock import AsyncMock

    from dbas.preflight import ImportPlan, PlanCategory
    from dbas.restore_contracts import IdRemapTable, RestoreOutcome, RollbackLedger
    from dbas.restore_orchestrator import ImporterStep, run_restore

    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)
    rows = _rows()

    async def _alert_step(ctx):
        with patch_ssrf_dns(LAN_IP):
            await import_alert_methods(archive_rows=rows, selected=True, report=ctx.report)
        return None

    async def _m3u_step(ctx):
        ctx.report.category(EntityType.M3U_ACCOUNT).created += 1
        ctx.ledger.record_created(EntityType.M3U_ACCOUNT, 7, "Provider")
        return None

    client = AsyncMock()
    report = await run_restore(
        plan=ImportPlan(manifest={"schema_version": 1}, categories=[
            PlanCategory(entity_type=EntityType.M3U_ACCOUNT, entities=[{"id": 1, "name": "Provider"}]),
        ]),
        client=client,
        steps=[ImporterStep(EntityType.M3U_ACCOUNT, _m3u_step),
               ImporterStep(EntityType.ALERT_METHOD, _alert_step)],
        report=RestoreReport(is_dry_run=False),
        ledger=RollbackLedger(restore_id="lbkez"),
        remap=IdRemapTable(),
        confirm_apply=True,
        ledger_dir=tmp_path,
    )

    client.delete_m3u_account.assert_not_awaited()
    assert report.outcome == RestoreOutcome.SUCCESS
    assert _names(test_session) == {("discord", "Errors"), ("smtp", "Email")}
    assert sum("was not restored" in note for note in report.notes) == 2
