"""A Schedules Direct password supplied on the sync target reaches an EPG source B already has.

The sync guide says the password entered on the sync target "is sent on the
next cycle" and "re-sent every cycle". Before this fix it was only sent when
the cycle CREATED the Schedules Direct source on B. The engine wrote the
password into the plan, but the EPG importer matched B's existing row by
``(source_type, name)``, skipped it ``ALREADY_EXISTS_IDENTICAL``, and wrote
nothing. The blank-address repair covers only the fields B returns (``url``,
``username``), and ``password`` is write-only on Dispatcharr, so it never
entered that path. A replica whose SD source predates the password, or whose
password the operator later corrected, never received it.

The behaviour pinned here, sync only:

* a password the operator supplied on the target is written to B's existing
  SD source on every apply, never read back or compared (B never returns it);
* no supplied password means no write at all, so B's own value is never
  cleared;
* only ``schedules_direct`` sources receive it;
* a refused write is reported as an action item, not a failed category;
* the run notes name the source and never the value;
* a preview and the one-shot archive restore write nothing to existing rows.

Synthetic fixtures only: every credential below is invented, and a credential
comparison is asserted as a bool so a failure never prints the value. This
proves the code path against a fake Dispatcharr, not real Schedules Direct
behaviour. Conventions: ``docs/pytest_conventions.md``.
"""
from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger
from tasks.dbas_sync import DbasSyncTask
from tests.fixtures.sync_harness import StatefulDispatcharrFake, SyncHarness

_SD_NAME = "Schedules Direct Lineup"
_SD_USER = "synthetic-sd-user"
_SD_PASS = "synthetic-sd-pass-1"
_SD_PASS_ROTATED = "synthetic-sd-pass-2"
_B_OWN_PASS = "synthetic-b-own-pass"


def _sd_row(**extra) -> dict:
    return {
        "name": _SD_NAME,
        "source_type": "schedules_direct",
        "m3u_account": None,
        "username": _SD_USER,
        **extra,
    }


def _source_with_sd() -> StatefulDispatcharrFake:
    """A carries the SD source WITHOUT a password: Dispatcharr never returns it."""
    source = StatefulDispatcharrFake.seeded_source()
    source.epg_sources.create(_sd_row())
    return source


def _dest_with_sd(**extra) -> StatefulDispatcharrFake:
    dest = StatefulDispatcharrFake.empty_dest()
    dest.epg_sources.create(_sd_row(**extra))
    return dest


def _b_row(dest: StatefulDispatcharrFake, name: str) -> dict:
    return next(row for row in dest.epg_sources.list() if row["name"] == name)


def _b_password_is(dest: StatefulDispatcharrFake, name: str, expected) -> bool:
    """Read the FAKE's store directly; a real B never returns this field."""
    return _b_row(dest, name).get("password") == expected


def _supplying(password):
    """Stand in for the target's stored, encrypted SD password."""
    return patch(
        "cloud_storage.crypto.decrypt_credentials",
        return_value={"password": password} if password else None,
    )


def _harness(source, dest, password) -> SyncHarness:
    harness = SyncHarness(source=source, dest=dest)
    harness.target.schedules_direct_password = "encrypted-sd-blob" if password else None
    return harness


def _epg(report):
    return next(c for c in report.categories if c.entity_type == EntityType.EPG_SOURCE)


def _assert_no_secret(text: str) -> None:
    for secret in (_SD_PASS, _SD_PASS_ROTATED, _B_OWN_PASS):
        assert secret not in text


@pytest.mark.asyncio
async def test_control_a_fresh_b_receives_the_password_on_create(tmp_path):
    """The create path always carried it; this proves the supply wiring works."""
    source = _source_with_sd()
    dest = StatefulDispatcharrFake.empty_dest()

    with _supplying(_SD_PASS):
        await _harness(source, dest, _SD_PASS).run(confirm_apply=True, ledger_dir=tmp_path)

    assert _b_password_is(dest, _SD_NAME, _SD_PASS), "the create path lost the password"


@pytest.mark.asyncio
async def test_the_supplied_password_reaches_an_sd_source_b_already_has(tmp_path, caplog):
    source = _source_with_sd()
    dest = _dest_with_sd()
    dest_id = _b_row(dest, _SD_NAME)["id"]

    with _supplying(_SD_PASS), caplog.at_level(logging.DEBUG):
        report = await _harness(source, dest, _SD_PASS).run(
            confirm_apply=True, ledger_dir=tmp_path
        )

    # The same row, now holding the password: written in place, not duplicated.
    assert [r["id"] for r in dest.epg_sources.list() if r["name"] == _SD_NAME] == [dest_id]
    assert _b_password_is(dest, _SD_NAME, _SD_PASS), "B's SD source did not receive the password"
    epg = _epg(report)
    assert epg.failed == 0
    assert _SD_NAME not in {d.label for d in report.credential_reentry_details}
    # The write is named on the run, without the value.
    assert any(_SD_NAME in note and "password" in note for note in report.notes)
    message = DbasSyncTask._summary_message(report, False, report.outcome.value)
    for text in [message, caplog.text, *report.notes]:
        _assert_no_secret(text)


@pytest.mark.asyncio
async def test_a_corrected_password_is_sent_on_the_next_cycle(tmp_path):
    """Every apply re-sends it, so a correction on the target reaches B."""
    source = _source_with_sd()
    dest = _dest_with_sd()

    with _supplying(_SD_PASS):
        await _harness(source, dest, _SD_PASS).run(confirm_apply=True, ledger_dir=tmp_path)
    with _supplying(_SD_PASS_ROTATED):
        await _harness(source, dest, _SD_PASS_ROTATED).run(
            confirm_apply=True, ledger_dir=tmp_path
        )

    assert _b_password_is(dest, _SD_NAME, _SD_PASS_ROTATED), "the corrected password did not reach B"


@pytest.mark.asyncio
async def test_no_supplied_password_never_clears_bs_own(tmp_path):
    source = _source_with_sd()
    dest = _dest_with_sd(password=_B_OWN_PASS)
    writes: list[int] = []
    real_update = dest.update_epg_source

    async def _recording(source_id, data):
        writes.append(source_id)
        return await real_update(source_id, data)

    dest.update_epg_source = _recording
    with _supplying(None):
        report = await _harness(source, dest, None).run(confirm_apply=True, ledger_dir=tmp_path)

    assert _b_password_is(dest, _SD_NAME, _B_OWN_PASS), "B's own password was changed"
    assert _b_row(dest, _SD_NAME)["id"] not in writes
    assert _epg(report).failed == 0


@pytest.mark.asyncio
async def test_only_schedules_direct_sources_receive_it(tmp_path):
    """A's XMLTV row carrying a password is not blind-written onto B's existing row."""
    source = _source_with_sd()
    dest = _dest_with_sd()
    dest.epg_sources.create(
        {"name": "EPG One", "source_type": "xmltv", "m3u_account": None,
         "url": "http://epg-one.test/guide.xml"}
    )

    with _supplying(_SD_PASS):
        await _harness(source, dest, _SD_PASS).run(confirm_apply=True, ledger_dir=tmp_path)

    assert "password" not in _b_row(dest, "EPG One")


@pytest.mark.asyncio
async def test_a_refused_write_is_reported_not_failed(tmp_path, caplog):
    source = _source_with_sd()
    dest = _dest_with_sd()
    dest_id = _b_row(dest, _SD_NAME)["id"]

    async def _refuse(source_id, data):
        raise RuntimeError("upstream refused")

    dest.update_epg_source = _refuse
    with _supplying(_SD_PASS), caplog.at_level(logging.DEBUG):
        report = await _harness(source, dest, _SD_PASS).run(
            confirm_apply=True, ledger_dir=tmp_path
        )

    assert "password" not in _b_row(dest, _SD_NAME)
    assert _epg(report).failed == 0
    detail = next(d for d in report.credential_reentry_details if d.label == _SD_NAME)
    assert detail.fields == ["password"]
    assert detail.destination_id == dest_id
    message = DbasSyncTask._summary_message(report, False, report.outcome.value)
    assert "credentials re-entered" in message
    # The warning names what was refused from the flags, not the field list.
    assert (
        "Could not write the Schedules Direct credential on existing source "
        "'%s'" % _SD_NAME
    ) in caplog.text
    for text in [message, caplog.text, *report.notes]:
        _assert_no_secret(text)


@pytest.mark.asyncio
async def test_the_preview_writes_nothing(tmp_path):
    source = _source_with_sd()
    dest = _dest_with_sd()

    with _supplying(_SD_PASS):
        await _harness(source, dest, _SD_PASS).run(ledger_dir=tmp_path)

    assert "password" not in _b_row(dest, _SD_NAME)


@pytest.mark.asyncio
async def test_restore_never_writes_a_password_to_an_existing_source():
    """The one-shot archive restore does not write to existing rows."""
    from dbas.importers.epg_sources import import_epg_sources

    dest = _dest_with_sd()
    report = RestoreReport(is_dry_run=False)
    await import_epg_sources(
        archive_sources=[{"id": 41, **_sd_row(password=_SD_PASS)}],
        client=dest,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="sd-password-restore"),
        remap=IdRemapTable(),
        is_dry_run=False,
    )

    assert "password" not in _b_row(dest, _SD_NAME)
