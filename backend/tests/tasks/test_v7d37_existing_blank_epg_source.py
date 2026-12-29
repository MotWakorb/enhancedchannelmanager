"""An EPG source already on B with no address is repaired by sync, not skipped.

Bead ``enhancedchannelmanager-v7d37``, the verify-first half: does the
EPG importer's identity-collision skip leave a pre-existing blank destination
URL unrepaired under the current credential-carrying sync?

It did. Reproduced against the stateful two-instance harness: B holds
'Provider XC EPG' (xmltv) with ``url=""``, the state every XC guide source was
left in by a sync from before ADR-013 amendment (b), when the credential-
bearing address was stripped whole. A now carries the full address. The
importer matched B's row by ``(source_type, name)``, skipped it
``ALREADY_EXISTS_IDENTICAL`` and wrote nothing, and the credentials-still-
missing report derives its list from the fields the ARTIFACT redacted, of
which there are none now, so nothing was reported either. Two cycles later B's
address was still blank, and the run's only line was "1 channel(s) restored
without an EPG link", naming no source and no action. A FRESH B was never
affected (the create path writes the whole address,
``test_sync_xc_guide_url_visibility.py``); only a B that already had the row.

The repair, sync-only, like the M3U convergence ``converge_existing`` flag:
a readable address field (``url``, ``username``) that B holds blank and A
carries is written onto B's existing row. A present value on B is not
overwritten (that would be full source-wins convergence for EPG sources, a
separate scope), and the write-only ``password`` is never compared, because B
never returns it. A refused write, and the one-shot restore path (which does
not write to existing rows), REPORT the missing field as an action item rather
than staying silent.

Synthetic fixtures only: the provider and its credentials are invented. This
proves the code path against a fake Dispatcharr, not real-provider behaviour.
Conventions: ``docs/pytest_conventions.md``.
"""
from __future__ import annotations

import logging

import pytest

from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger
from tasks.dbas_sync import DbasSyncTask
from tests.fixtures.sync_harness import StatefulDispatcharrFake, SyncHarness
from tests.tasks.test_sync_xc_guide_url_visibility import _b_row, _source_with_guide

_XC_USER = "synthetic-xc-user"
_XC_PASS = "synthetic-xc-pass"
_XC_GUIDE_URL = (
    "http://xc-provider.example.test:8080/xmltv.php"
    f"?username={_XC_USER}&password={_XC_PASS}"
)
_NAME = "Provider XC EPG"


def _dest_with_blank_source() -> StatefulDispatcharrFake:
    dest = StatefulDispatcharrFake.empty_dest()
    dest.epg_sources.create(
        {"name": _NAME, "source_type": "xmltv", "m3u_account": None, "url": ""}
    )
    return dest


def _holds_the_xc_address(dest: StatefulDispatcharrFake) -> bool:
    """Compared as a bool so a failure never prints the (synthetic) credential."""
    return _b_row(dest, _NAME)["url"] == _XC_GUIDE_URL


def _assert_no_credential(text: str) -> None:
    assert _XC_USER not in text
    assert _XC_PASS not in text


@pytest.mark.asyncio
async def test_sync_fills_in_the_blank_address_of_an_existing_source(tmp_path, caplog):
    source = _source_with_guide(_XC_GUIDE_URL, _NAME)
    dest = _dest_with_blank_source()
    dest_id = _b_row(dest, _NAME)["id"]

    with caplog.at_level(logging.DEBUG):
        report = await SyncHarness(source=source, dest=dest).run(
            confirm_apply=True, ledger_dir=tmp_path
        )

    # The SAME row, now with A's address: repaired in place, not duplicated.
    assert [r["id"] for r in dest.epg_sources.list() if r["name"] == _NAME] == [dest_id]
    assert _holds_the_xc_address(dest), "B's blank url was not repaired"
    epg = next(c for c in report.categories if c.entity_type == EntityType.EPG_SOURCE)
    assert epg.updated == 1
    assert epg.failed == 0
    # Nothing left for the operator to re-enter on this source.
    assert _NAME not in {d.label for d in report.credential_reentry_details}
    # The repair is named on the run (field names only), and says when the
    # guide data follows.
    assert any(_NAME in note and "url" in note for note in report.notes)
    message = DbasSyncTask._summary_message(report, False, report.outcome.value)
    for text in [message, caplog.text, *report.notes]:
        _assert_no_credential(text)


@pytest.mark.asyncio
async def test_links_follow_once_b_has_fetched_the_repaired_guide(tmp_path):
    """End to end: address repaired, B downloads, the next cycle links the channel.

    B's own refresh is simulated by adding the guide row a download would
    produce; the sync itself does not trigger provider downloads (ADR-013 S9).
    """
    source = _source_with_guide(_XC_GUIDE_URL, _NAME)
    dest = _dest_with_blank_source()

    first = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )
    assert _holds_the_xc_address(dest), "B's blank url was not repaired"
    assert first.epg_links_unrestored == 1

    dest.epg_data.create({"name": "Northwind News guide", "tvg_id": "northwind.news"})
    second = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert second.epg_links_unrestored == 0
    assert [c.get("epg_data_id") for c in dest.channels.list()] != [None]
    # Already repaired: the second cycle writes nothing to the source.
    epg = next(c for c in second.categories if c.entity_type == EntityType.EPG_SOURCE)
    assert epg.updated == 0


@pytest.mark.asyncio
async def test_the_preview_predicts_the_repair_and_writes_nothing(tmp_path):
    source = _source_with_guide(_XC_GUIDE_URL, _NAME)
    dest = _dest_with_blank_source()

    report = await SyncHarness(source=source, dest=dest).run(ledger_dir=tmp_path)

    assert _b_row(dest, _NAME)["url"] == ""
    epg = next(c for c in report.categories if c.entity_type == EntityType.EPG_SOURCE)
    assert epg.would_update == 1


@pytest.mark.asyncio
async def test_a_refused_repair_is_reported_as_an_address_to_re_enter(tmp_path):
    source = _source_with_guide(_XC_GUIDE_URL, _NAME)
    dest = _dest_with_blank_source()
    dest_id = _b_row(dest, _NAME)["id"]

    async def _refuse(source_id, data):
        raise RuntimeError("upstream refused")

    dest.update_epg_source = _refuse
    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _b_row(dest, _NAME)["url"] == ""
    detail = next(d for d in report.credential_reentry_details if d.label == _NAME)
    assert detail.fields == ["url"]
    assert detail.destination_id == dest_id
    message = DbasSyncTask._summary_message(report, False, report.outcome.value)
    assert "1 source(s) need their URL re-entered" in message
    _assert_no_credential(message)


@pytest.mark.asyncio
async def test_a_present_address_on_b_is_left_alone(tmp_path):
    """This repair fills a BLANK; it is not source-wins convergence."""
    source = _source_with_guide(_XC_GUIDE_URL, _NAME)
    dest = StatefulDispatcharrFake.empty_dest()
    other = "http://other-provider.example.test/guide.xml"
    dest.epg_sources.create(
        {"name": _NAME, "source_type": "xmltv", "m3u_account": None, "url": other}
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _b_row(dest, _NAME)["url"] == other
    epg = next(c for c in report.categories if c.entity_type == EntityType.EPG_SOURCE)
    assert epg.updated == 0


@pytest.mark.asyncio
async def test_restore_reports_the_blank_address_instead_of_staying_silent():
    """The one-shot restore path does not write to existing rows; it reports."""
    from dbas.importers.epg_sources import import_epg_sources

    dest = _dest_with_blank_source()
    dest_id = _b_row(dest, _NAME)["id"]
    report = RestoreReport(is_dry_run=False)
    await import_epg_sources(
        archive_sources=[{
            "id": 41, "name": _NAME, "source_type": "xmltv",
            "m3u_account": None, "url": _XC_GUIDE_URL,
        }],
        client=dest,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="v7d37-restore"),
        remap=IdRemapTable(),
        is_dry_run=False,
    )

    assert _b_row(dest, _NAME)["url"] == ""
    detail = next(d for d in report.credential_reentry_details if d.label == _NAME)
    assert detail.fields == ["url"]
    assert detail.destination_id == dest_id
