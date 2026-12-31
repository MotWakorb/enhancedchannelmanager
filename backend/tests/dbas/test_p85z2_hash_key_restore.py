"""bead enhancedchannelmanager-p85z2: an M3U account's hash_key in backups.

A Dispatcharr 0.33+ account carries ``hash_key`` at top level (the fields that
identify its streams; ``null`` = the global default) and mirrors it in
``custom_properties.hash_key``. Dispatcharr ignores ``custom_properties.hash_key``
on write: only the typed field sets it (0.35.1 ``apps/m3u/serializers.py``
``create``/``update``). Field order does not matter to Dispatcharr's hashing
(``Stream.generate_hash_key`` sorts its keys).

What a restore and a sync must do:

* The CREATE carries the account's hash_key, so the key is set before the
  account's first refresh (the importer never refreshes at import; the deferred
  phase does, later). No separate hash_key PATCH follows.
* A hash_key this Dispatcharr does not know (a newer source) is cleaned with
  the shared validator (``dbas.dispatcharr_validation.parse_m3u_hash_key``):
  unknown fields are dropped and named in a note; nothing usable left means the
  account is created on the global default, with a note. An unusable value would
  otherwise be a 400 on the create, and M3U accounts are a fatal category.
* A destination too old to have per-account hash keys (its create answer has no
  ``hash_key``) is named in a note: the backup's choice was not applied.
* Account comparison (sync convergence) shows no false diff: the same fields in
  another order, ``null`` versus ``""``, and ``custom_properties.hash_key`` (a
  mirror a PATCH cannot write) are not drift. A real difference is drift on
  ``hash_key`` alone.
"""
import pytest
from unittest.mock import AsyncMock

from dbas.importers.m3u_accounts import build_convergence_patch, import_m3u_accounts
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger


NAME = "Synth Provider"


def _archive(hash_key, *, custom_hash_key="same"):
    custom = {"enable_vod": False, "auto_enable_new_groups_live": True}
    mirror = hash_key if custom_hash_key == "same" else custom_hash_key
    if mirror:
        custom["hash_key"] = mirror
    return {
        "id": 2,
        "name": NAME,
        "server_url": "http://origin.invalid/playlist.m3u",
        "account_type": "STD",
        "max_streams": 0,
        "custom_properties": custom,
        "hash_key": hash_key,
        "channel_groups": [],
    }


def _client(*, supports_hash_key=True):
    client = AsyncMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])

    async def _create(payload):
        body = {"id": 901, **payload}
        if supports_hash_key:
            body["hash_key"] = payload.get("hash_key") or None
        else:
            body.pop("hash_key", None)
        return body

    client.create_m3u_account = AsyncMock(side_effect=_create)
    client.patch_m3u_account = AsyncMock(return_value={})
    client.refresh_m3u_account = AsyncMock()
    return client


async def _restore(archive_accounts, client):
    report = RestoreReport(is_dry_run=False)
    result = await import_m3u_accounts(
        archive_accounts=archive_accounts,
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="p85z2"),
        remap=IdRemapTable(),
    )
    return report, result


def _sent(client):
    return client.create_m3u_account.await_args.args[0]


# ---------------------------------------------------------------------------
# Restore (create path)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_create_carries_the_hash_key_before_any_refresh():
    client = _client()
    report, result = await _restore([_archive("tvg_id,name")], client)
    assert _sent(client)["hash_key"] == "tvg_id,name"
    # Set on create, so nothing refreshes or patches it during import.
    client.refresh_m3u_account.assert_not_called()
    client.patch_m3u_account.assert_not_called()
    assert report.category(EntityType.M3U_ACCOUNT).created == 1
    assert not [n for n in report.notes if "hash key" in n.lower()]


@pytest.mark.asyncio
async def test_the_mirror_in_custom_properties_is_not_sent():
    client = _client()
    await _restore([_archive("tvg_id,name")], client)
    assert "hash_key" not in _sent(client)["custom_properties"]


@pytest.mark.asyncio
async def test_the_global_default_sends_no_hash_key():
    client = _client()
    report, _ = await _restore([_archive(None)], client)
    assert "hash_key" not in _sent(client)
    assert not [n for n in report.notes if "hash key" in n.lower()]


@pytest.mark.asyncio
async def test_a_spaced_hash_key_is_normalized():
    client = _client()
    await _restore([_archive(" name , url ")], client)
    assert _sent(client)["hash_key"] == "name,url"


@pytest.mark.asyncio
async def test_unknown_fields_are_dropped_and_named():
    client = _client()
    report, _ = await _restore([_archive("name,future_field")], client)
    assert _sent(client)["hash_key"] == "name"
    notes = [n for n in report.notes if "hash key" in n.lower()]
    assert len(notes) == 1
    assert NAME in notes[0] and "future_field" in notes[0]


@pytest.mark.asyncio
async def test_nothing_usable_creates_on_the_global_default_with_a_note():
    client = _client()
    report, _ = await _restore([_archive("future_field")], client)
    assert "hash_key" not in _sent(client)
    notes = [n for n in report.notes if "hash key" in n.lower()]
    assert len(notes) == 1 and "global default" in notes[0]
    assert report.category(EntityType.M3U_ACCOUNT).created == 1
    assert report.category(EntityType.M3U_ACCOUNT).failed == 0


@pytest.mark.asyncio
async def test_a_destination_without_hash_keys_is_reported_not_silent():
    client = _client(supports_hash_key=False)
    report, _ = await _restore([_archive("tvg_id,name")], client)
    notes = [n for n in report.notes if "hash key" in n.lower()]
    assert len(notes) == 1
    assert NAME in notes[0] and "0.33" in notes[0]


@pytest.mark.asyncio
async def test_the_dry_run_reports_the_cleanup_too():
    client = _client()
    report = RestoreReport(is_dry_run=True)
    await import_m3u_accounts(
        archive_accounts=[_archive("name,future_field")], client=client, selected=True,
        report=report, ledger=RollbackLedger(restore_id="p85z2"), remap=IdRemapTable(),
        is_dry_run=True,
    )
    client.create_m3u_account.assert_not_called()
    assert [n for n in report.notes if "future_field" in n]


# ---------------------------------------------------------------------------
# Account comparison (sync convergence): no false diff
# ---------------------------------------------------------------------------


def _existing(hash_key, *, mirror=True, readable=True):
    custom = {"enable_vod": False, "auto_enable_new_groups_live": True}
    if hash_key and mirror:
        custom["hash_key"] = hash_key
    row = {
        "id": 900,
        "name": NAME,
        "server_url": "http://origin.invalid/playlist.m3u",
        "account_type": "STD",
        "max_streams": 0,
        "custom_properties": custom,
    }
    if readable:
        row["hash_key"] = hash_key
    return row


@pytest.mark.parametrize("source,dest", [
    ("tvg_id,name", "name,tvg_id"),
    ("name, tvg_id", "tvg_id,name"),
    (None, None),
    (None, ""),
    ("", None),
    ("url", "url"),
])
def test_equal_field_sets_are_not_drift(source, dest):
    patch, drifted = build_convergence_patch(_archive(source), _existing(dest), IdRemapTable())
    assert drifted == []
    assert patch == {}


def test_an_old_destination_that_does_not_return_hash_key_is_not_drift():
    archive = _archive("tvg_id,name")
    existing = _existing(None, readable=False)
    patch, drifted = build_convergence_patch(archive, existing, IdRemapTable())
    assert drifted == []
    assert patch == {}


@pytest.mark.parametrize("source,dest,sent", [
    ("url", None, "url"),
    ("url", "tvg_id,name", "url"),
    (None, "url", None),
])
def test_a_real_difference_is_drift_on_hash_key_only(source, dest, sent):
    patch, drifted = build_convergence_patch(_archive(source), _existing(dest), IdRemapTable())
    assert drifted == ["hash_key"]
    assert patch == {"hash_key": sent}
