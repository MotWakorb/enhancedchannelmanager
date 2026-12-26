"""The DBAS restore writes M3U account profiles (bead 56kbr).

Before this bead no restore path wrote a profile: Dispatcharr marks ``profiles``
read-only on the account serializer, so every restored account came back with
only its auto-created default. These tests drive ``import_m3u_accounts`` with
``restore_profiles=True`` (the archive-restore registries) against a fake client
that answers like the throwaway Dispatcharr 0.35.1 recorded in
``tests/fixtures/dispatcharr_m3u_profiles_recorded.json``.

Every login is synthetic.
"""
import json
import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import m3u_pattern_credentials as mpc
from credential_sentinel import REDACTION_SENTINEL
from dbas.importers.m3u_accounts import import_m3u_accounts
from dbas.preflight import ImportPlan, PlanCategory
from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    RestoreOutcome,
    RestoreReport,
    RollbackLedger,
    SkipReason,
)
from dbas.restore_orchestrator import ApplyContext, ImporterStep, run_restore, run_rollback

USER = "zz56kbr-user"
PASSWORD = "zz56kbr.Pw+(9)"
ALT = "zz56kbr-alt/zz56kbr-alt-secret"
SERVER = "http://provider.example.test:8080"
SEARCH = r"^(.*)/live/%s/%s/(.*)$" % (re.escape(USER), re.escape(PASSWORD))
REPLACE = "$1/live/%s/$2" % ALT
SECRETS = (USER, PASSWORD, ALT, SEARCH, REPLACE)


class FakeDispatcharr:
    """Answers like Dispatcharr 0.35.1's account and profile endpoints."""

    def __init__(self, existing=None, refuse_profile_create=None):
        self.accounts = {a["id"]: a for a in (existing or [])}
        self.next_id = 100
        self.calls = []
        self.refuse_profile_create = refuse_profile_create

    def _id(self):
        self.next_id += 1
        return self.next_id

    async def get_m3u_accounts(self):
        return [json.loads(json.dumps(a)) for a in self.accounts.values()]

    async def create_m3u_account(self, payload):
        self.calls.append(("create_account", payload.get("name")))
        aid = self._id()
        default = {"id": self._id(), "name": "%s Default" % payload["name"], "is_default": True,
                   "max_streams": payload.get("max_streams", 0), "is_active": True,
                   "search_pattern": "^(.*)$", "replace_pattern": "$1"}
        account = {"id": aid, "name": payload["name"], "profiles": [default],
                   **{k: payload.get(k) for k in ("server_url", "username", "password")}}
        self.accounts[aid] = account
        return json.loads(json.dumps(account))

    async def get_m3u_profiles(self, account_id):
        return json.loads(json.dumps(self.accounts[account_id]["profiles"]))

    async def create_m3u_profile(self, account_id, body):
        self.calls.append(("create_profile", account_id, dict(body)))
        if self.refuse_profile_create is not None:
            raise self.refuse_profile_create
        profile = {"id": self._id(), "is_default": False, **body}
        self.accounts[account_id]["profiles"].append(profile)
        return dict(profile)

    async def update_m3u_profile(self, account_id, profile_id, body):
        self.calls.append(("update_profile", account_id, profile_id, dict(body)))
        for profile in self.accounts[account_id]["profiles"]:
            if profile["id"] == profile_id:
                profile.update(body)
                return dict(profile)
        raise AssertionError("no such profile")

    async def delete_m3u_profile(self, account_id, profile_id):
        self.calls.append(("delete_profile", account_id, profile_id))

    async def delete_m3u_account(self, account_id):
        self.calls.append(("delete_account", account_id))

    def sent(self, kind):
        return [c for c in self.calls if c[0] == kind]

    def __getattr__(self, name):
        # The rollback builds its whole delete map; the other types are unused here.
        if name.startswith("delete_"):
            return AsyncMock()
        raise AttributeError(name)


def _default(pid=11, name="Provider Default"):
    return {"id": pid, "name": name, "is_default": True, "max_streams": 2, "is_active": True,
            "search_pattern": "^(.*)$", "replace_pattern": "$1"}


def _alt(pid=12, name="Second login", **extra):
    return {"id": pid, "name": name, "is_default": False, "max_streams": 3, "is_active": False,
            "search_pattern": SEARCH, "replace_pattern": REPLACE, **extra}


def _archived(*, with_login=True, profiles=None):
    account = {"id": 5, "name": "Provider", "account_type": "XC", "server_url": SERVER,
               "username": USER if with_login else REDACTION_SENTINEL,
               "password": PASSWORD if with_login else REDACTION_SENTINEL,
               "max_streams": 2,
               "profiles": profiles if profiles is not None else [_default(), _alt()]}
    if not with_login:
        # A standard backup: the login in the patterns is a placeholder.
        account = mpc.redact_account_profile_patterns({**account, "username": USER, "password": PASSWORD})
        account["username"] = account["password"] = REDACTION_SENTINEL
    return account


def _existing(profiles=None):
    return {"id": 40, "name": "Provider", "server_url": SERVER, "username": USER, "password": PASSWORD,
            "status": "success", "stream_count": 10,
            "profiles": profiles if profiles is not None else [_default(pid=41)]}


async def _restore(client, archived, *, is_dry_run=False, restore_profiles=True):
    report = RestoreReport(is_dry_run=is_dry_run)
    ledger = RollbackLedger(restore_id="56kbr")
    remap = IdRemapTable()
    await import_m3u_accounts(
        archive_accounts=[archived], client=client, selected=True, report=report,
        ledger=ledger, remap=remap, is_dry_run=is_dry_run, restore_profiles=restore_profiles,
    )
    return report, ledger, remap


def _profile_cat(report):
    return report.category(EntityType.M3U_ACCOUNT_PROFILE)


def _assert_no_secret(report):
    rendered = json.dumps(report.model_dump(mode="json"))
    for secret in SECRETS:
        assert secret not in rendered
    assert not mpc.pattern_has_placeholder(rendered)


# --- created accounts ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_created_account_gets_its_extra_profile_and_the_ledger_can_undo_it():
    client = FakeDispatcharr()
    report, ledger, remap = await _restore(client, _archived())
    (create,) = client.sent("create_profile")
    _, account_id, body = create
    assert body == {"name": "Second login", "max_streams": 3, "is_active": False,
                    "search_pattern": SEARCH, "replace_pattern": REPLACE}
    cat = _profile_cat(report)
    assert (cat.created, cat.updated, cat.failed) == (1, 0, 0)
    entry = next(e for e in ledger.entries if e.entity_type == EntityType.M3U_ACCOUNT_PROFILE)
    assert entry.parent_id == account_id
    assert entry.label == "Provider / Second login"
    assert remap.resolve(EntityType.M3U_ACCOUNT_PROFILE, 12) == entry.destination_id
    # The default profile is matched, never ledgered: Dispatcharr deletes a
    # default when asked (recorded 204).
    assert remap.resolve(EntityType.M3U_ACCOUNT_PROFILE, 11) is not None
    assert sum(1 for e in ledger.entries if e.entity_type == EntityType.M3U_ACCOUNT_PROFILE) == 1
    _assert_no_secret(report)


@pytest.mark.asyncio
async def test_the_dry_run_predicts_what_the_apply_does():
    preview_client = FakeDispatcharr()
    preview, _, _ = await _restore(preview_client, _archived(), is_dry_run=True)
    assert preview_client.sent("create_profile") == []
    assert preview_client.sent("create_account") == []
    applied, _, _ = await _restore(FakeDispatcharr(), _archived())
    p, a = _profile_cat(preview), _profile_cat(applied)
    assert (p.would_create, p.would_update, p.would_skip) == (a.created, a.updated, a.skipped)
    assert [d.label for d in p.skip_details] == [d.label for d in a.skip_details]


@pytest.mark.asyncio
async def test_a_standard_backup_names_the_profile_and_sends_no_placeholder():
    client = FakeDispatcharr()
    report, _, _ = await _restore(client, _archived(with_login=False))
    assert client.sent("create_profile") == []
    sent = json.dumps(client.calls)
    assert not mpc.pattern_has_placeholder(sent)
    assert mpc.PATTERN_WITHHELD not in sent
    cat = _profile_cat(report)
    (skip,) = [d for d in cat.skip_details if d.reason == SkipReason.PROFILE_PATTERNS_WITHHELD]
    assert skip.label == "Provider / Second login"
    assert any("M3U account 'Provider', profile 'Second login'" in n for n in report.notes)
    _assert_no_secret(report)


@pytest.mark.asyncio
async def test_the_standard_backup_dry_run_names_the_same_profile():
    report, _, _ = await _restore(FakeDispatcharr(), _archived(with_login=False), is_dry_run=True)
    cat = _profile_cat(report)
    assert [d.label for d in cat.skip_details if d.reason == SkipReason.PROFILE_PATTERNS_WITHHELD] == [
        "Provider / Second login"
    ]
    assert any("will not be added" in n for n in report.notes)


# --- matched accounts --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_matched_account_never_pairs_its_login_with_a_crafted_pattern():
    collector = _alt(pid=13, name="Mirror", search_pattern="^(.*)$",
                     replace_pattern="http://zz-collector.example.test/$1")
    client = FakeDispatcharr(existing=[_existing()])
    archived = _archived(with_login=False, profiles=[_default(), collector])
    report, _, _ = await _restore(client, archived)
    assert client.sent("create_profile") == []
    assert "zz-collector" not in json.dumps(client.calls)
    cat = _profile_cat(report)
    assert [d.label for d in cat.skip_details if d.reason == SkipReason.PROFILE_PATTERNS_WITHHELD] == [
        "Provider / Mirror"
    ]


@pytest.mark.asyncio
async def test_a_matched_account_gets_profiles_when_the_backup_carries_the_same_login():
    client = FakeDispatcharr(existing=[_existing()])
    report, ledger, _ = await _restore(client, _archived())
    (create,) = client.sent("create_profile")
    assert create[1] == 40
    assert ledger.entries[-1].parent_id == 40
    assert _profile_cat(report).created == 1


@pytest.mark.asyncio
async def test_a_matched_profile_is_patched_and_not_ledgered():
    existing = _existing(profiles=[_default(pid=41), _alt(pid=42, max_streams=1)])
    client = FakeDispatcharr(existing=[existing])
    report, ledger, _ = await _restore(client, _archived())
    (update,) = client.sent("update_profile")
    assert update[1:3] == (40, 42)
    assert update[3]["max_streams"] == 3
    assert {"search_pattern", "replace_pattern"} <= set(update[3])
    assert _profile_cat(report).updated == 1
    assert all(e.entity_type != EntityType.M3U_ACCOUNT_PROFILE for e in ledger.entries)


@pytest.mark.asyncio
async def test_a_one_shot_restore_without_the_flag_writes_no_profile():
    """The sync path and older callers: no flag, no profile traffic."""
    client = FakeDispatcharr()
    report, _, _ = await _restore(client, _archived(), restore_profiles=False)
    assert client.sent("create_profile") == []
    assert all(c.entity_type != EntityType.M3U_ACCOUNT_PROFILE for c in report.categories)


# --- validation and refusals --------------------------------------------------------


@pytest.mark.asyncio
async def test_an_invalid_pattern_is_named_and_not_sent_and_the_rest_restores():
    broken = _alt(pid=14, name="Broken", search_pattern="^(unclosed")
    client = FakeDispatcharr()
    report, _, _ = await _restore(client, _archived(profiles=[_default(), _alt(), broken]))
    assert [c[2]["name"] for c in client.sent("create_profile")] == ["Second login"]
    cat = _profile_cat(report)
    (failure,) = cat.failure_details
    assert failure.reason == FailureReason.VALIDATION_ERROR
    assert failure.label == "Provider / Broken"
    assert "unclosed" not in failure.message


@pytest.mark.asyncio
async def test_an_upstream_refusal_is_reported_without_echoing_the_pattern():
    request = httpx.Request("POST", "http://dispatcharr.test/api/m3u/accounts/1/profiles/")
    response = httpx.Response(400, json={"search_pattern": [SEARCH]}, request=request)
    error = httpx.HTTPStatusError("400", request=request, response=response)
    client = FakeDispatcharr(refuse_profile_create=error)
    report, ledger, _ = await _restore(client, _archived())
    cat = _profile_cat(report)
    (failure,) = cat.failure_details
    assert failure.reason == FailureReason.UPSTREAM_API_ERROR
    assert failure.label == "Provider / Second login"
    assert all(e.entity_type != EntityType.M3U_ACCOUNT_PROFILE for e in ledger.entries)
    _assert_no_secret(report)


# --- rollback --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rollback_deletes_a_created_profile_under_its_account(tmp_path):
    client = FakeDispatcharr()
    ledger = RollbackLedger(restore_id="56kbr-rb")
    ledger.record_created(EntityType.M3U_ACCOUNT, 40, "Provider")
    ledger.record_created(EntityType.M3U_ACCOUNT_PROFILE, 77, "Provider / Second login", parent_id=40)
    result = await run_rollback(ledger=ledger, client=client, ledger_dir=tmp_path)
    assert result.complete
    assert client.calls == [("delete_profile", 40, 77), ("delete_account", 40)]


@pytest.mark.asyncio
async def test_rollback_counts_an_already_gone_profile_as_compensated(tmp_path):
    client = FakeDispatcharr()
    request = httpx.Request("DELETE", "http://dispatcharr.test/api/m3u/accounts/40/profiles/77/")
    client.delete_m3u_profile = AsyncMock(side_effect=httpx.HTTPStatusError(
        "404", request=request, response=httpx.Response(404, request=request)))
    ledger = RollbackLedger(restore_id="56kbr-404")
    ledger.record_created(EntityType.M3U_ACCOUNT_PROFILE, 77, "Provider / Second login", parent_id=40)
    result = await run_rollback(ledger=ledger, client=client, ledger_dir=tmp_path)
    assert result.complete


@pytest.mark.asyncio
async def test_a_profile_entry_without_its_account_is_residue_not_a_guess(tmp_path):
    client = FakeDispatcharr()
    ledger = RollbackLedger(restore_id="56kbr-orphan")
    ledger.record_created(EntityType.M3U_ACCOUNT_PROFILE, 77, "Provider / Second login")
    result = await run_rollback(ledger=ledger, client=client, ledger_dir=tmp_path)
    assert not result.complete
    assert client.calls == []


@pytest.mark.asyncio
async def test_a_rolled_back_run_says_profile_changes_stay(tmp_path):
    async def _profiles(ctx: ApplyContext):
        ctx.report.category(EntityType.M3U_ACCOUNT).created += 1
        ctx.ledger.record_created(EntityType.M3U_ACCOUNT, 40, "Provider")
        ctx.report.category(EntityType.M3U_ACCOUNT_PROFILE).updated += 1
        return None

    async def _fail(ctx: ApplyContext):
        cat = ctx.report.category(EntityType.CHANNEL)
        cat.failed += 1
        cat.failure_details.append(FailureDetail(reason=FailureReason.VALIDATION_ERROR,
                                                 label="x", message="refused"))
        return None

    plan = ImportPlan(manifest={"schema_version": 1}, categories=[
        PlanCategory(entity_type=EntityType.M3U_ACCOUNT, entities=[{"id": 1, "name": "P"}], selected=True)
    ])
    report = await run_restore(
        plan=plan, client=FakeDispatcharr(),
        steps=[ImporterStep(EntityType.M3U_ACCOUNT, _profiles), ImporterStep(EntityType.CHANNEL, _fail)],
        report=RestoreReport(is_dry_run=False), ledger=RollbackLedger(restore_id="56kbr-note"),
        remap=IdRemapTable(), confirm_apply=True, ledger_dir=tmp_path,
    )
    assert report.outcome == RestoreOutcome.PARTIAL_FAILED_ROLLED_BACK
    assert any("M3U account profile" in n and "not undone" in n for n in report.notes)


@pytest.mark.asyncio
async def test_a_refused_profile_does_not_roll_the_restore_back(tmp_path):
    request = httpx.Request("POST", "http://dispatcharr.test/api/m3u/accounts/1/profiles/")
    error = httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request))
    client = FakeDispatcharr(refuse_profile_create=error)

    async def _m3u(ctx: ApplyContext):
        await import_m3u_accounts(
            archive_accounts=[_archived()], client=ctx.client, selected=True, report=ctx.report,
            ledger=ctx.ledger, remap=ctx.remap, is_dry_run=ctx.is_dry_run, restore_profiles=True,
        )
        return None

    plan = ImportPlan(manifest={"schema_version": 1}, categories=[
        PlanCategory(entity_type=EntityType.M3U_ACCOUNT, entities=[_archived()], selected=True)
    ])
    report = await run_restore(
        plan=plan, client=client, steps=[ImporterStep(EntityType.M3U_ACCOUNT, _m3u)],
        report=RestoreReport(is_dry_run=False), ledger=RollbackLedger(restore_id="56kbr-nf"),
        remap=IdRemapTable(), confirm_apply=True, ledger_dir=tmp_path,
    )
    assert report.outcome == RestoreOutcome.COMPLETED_WITH_FAILURES
    assert client.sent("delete_account") == []


# --- wiring --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True])
async def test_the_archive_restore_registries_restore_profiles(is_dry_run):
    from dbas.restore_orchestrator import _importer_step_builders

    seen = {}

    async def _capture(**kwargs):
        seen.update(kwargs)
        from dbas.importers.m3u_accounts import M3uImportResult
        return M3uImportResult()

    ctx = ApplyContext(plan=ImportPlan(manifest={"schema_version": 1}, categories=[]),
                       client=FakeDispatcharr(), report=RestoreReport(is_dry_run=is_dry_run),
                       ledger=RollbackLedger(restore_id="w"), remap=IdRemapTable(), is_dry_run=is_dry_run)
    with patch("dbas.importers.m3u_accounts.import_m3u_accounts", side_effect=_capture):
        await _importer_step_builders()["m3u"](ctx)
    assert seen["restore_profiles"] is True


@pytest.mark.asyncio
async def test_cross_instance_sync_does_not_replicate_profiles():
    import tasks.dbas_sync_engine as engine

    seen = {}

    async def _capture(**kwargs):
        seen.update(kwargs)
        from dbas.importers.m3u_accounts import M3uImportResult
        return M3uImportResult()

    ctx = ApplyContext(plan=ImportPlan(manifest={"schema_version": 1}, categories=[]),
                       client=FakeDispatcharr(), report=RestoreReport(is_dry_run=False),
                       ledger=RollbackLedger(restore_id="s"), remap=IdRemapTable())
    with patch.object(engine, "import_m3u_accounts", side_effect=_capture):
        await engine._sync_m3u_step()(ctx)
    assert seen.get("restore_profiles", False) is False
