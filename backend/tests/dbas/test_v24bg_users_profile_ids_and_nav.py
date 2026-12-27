"""DBAS users restore: M3U profile allowlists and navigation entries
(bead enhancedchannelmanager-v24bg).

``custom_properties.allowed_m3u_profile_ids`` holds M3U account profile ids
from the SOURCE Dispatcharr. Forwarded unchanged, they bind a restored user to
whatever profiles hold those ids on the destination (the if05f class of bug).
They are remapped through the ``M3U_ACCOUNT_PROFILE`` namespace that the M3U
account step fills (bead 56kbr). An id with no match is dropped and named by
account and profile.

Dispatcharr's allowlist is tri-state (v0.35.1 ``apps/m3u/utils.py``
``get_allowed_m3u_profiles``): key absent means every profile, ``[]`` means
none, ``[ids]`` means those. So a dropped id can only narrow access, and the
key is never removed, which would widen it to every profile.

``navOrder`` and ``hiddenNav`` are checked against a fixed list
(``apps/accounts/serializers.py`` ``VALID_NAV_ITEM_IDS``, the same list from
v0.21.0 to v0.35.1). An unknown entry answers 400 and fails the user, so it is
dropped and named.

Ids are chosen so that forwarding them raw would bind different rows: the
source's profile ids (11, 12, 13) are not the ids the destination assigns.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from dbas.importers.m3u_accounts import import_m3u_accounts
from dbas.importers.users import import_users
from dbas.preflight import ImportPlan, PlanCategory
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger
from dbas.restore_orchestrator import ApplyContext, _importer_step_builders

ALLOWED = "allowed_m3u_profile_ids"
USER_WRITE_FIELDS = {"username", "email", "custom_properties", "user_level",
                     "is_staff", "is_superuser"}


class FakeDispatcharr:
    """Answers like Dispatcharr 0.35.1's M3U account, profile and user endpoints."""

    def __init__(self, version="0.35.1", first_id=100):
        self.version = version
        self.next_id = first_id
        self.accounts: dict[int, dict] = {}
        self.created_users: list[dict] = []

    def _id(self):
        self.next_id += 1
        return self.next_id

    # M3U accounts and profiles (bead 56kbr's endpoints)
    async def get_m3u_accounts(self):
        return [json.loads(json.dumps(a)) for a in self.accounts.values()]

    async def create_m3u_account(self, payload):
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
        profile = {"id": self._id(), "is_default": False, **body}
        self.accounts[account_id]["profiles"].append(profile)
        return dict(profile)

    async def update_m3u_profile(self, account_id, profile_id, body):
        for profile in self.accounts[account_id]["profiles"]:
            if profile["id"] == profile_id:
                profile.update(body)
                return dict(profile)
        raise AssertionError("no such profile")

    # Users
    async def get_current_user(self):
        return {"id": 1, "username": "operator"}

    async def get_users(self):
        return []

    async def get_user_schema_write_fields(self):
        return set(USER_WRITE_FIELDS)

    async def get_version(self, retry_on_401=True):
        if isinstance(self.version, Exception):
            raise self.version
        return {"version": self.version}

    async def create_user(self, payload, *, password=None):
        self.created_users.append(json.loads(json.dumps(payload)))
        return {"id": self._id(), **payload}

    def payload_of(self, username):
        return next(u for u in self.created_users if u["username"] == username)


def _archived_account():
    """One account with a default, a second profile and one Dispatcharr will not take."""
    return {
        "id": 5, "name": "Provider", "account_type": "XC",
        "server_url": "http://provider.example.test:8080",
        "username": "zzv24bg-user", "password": "zzv24bg-pass", "max_streams": 2,
        "profiles": [
            {"id": 11, "name": "Provider Default", "is_default": True, "max_streams": 2,
             "is_active": True, "search_pattern": "^(.*)$", "replace_pattern": "$1"},
            {"id": 12, "name": "Second login", "is_default": False, "max_streams": 1,
             "is_active": True, "search_pattern": "^(.*)/live/a/b/(.*)$",
             "replace_pattern": "$1/live/c/d/$2"},
            # An invalid regex: the profile restore refuses it, so it has no
            # destination profile to bind to.
            {"id": 13, "name": "Broken", "is_default": False, "max_streams": 1,
             "is_active": True, "search_pattern": "(", "replace_pattern": "$1"},
        ],
    }


def _archived_users():
    return [
        {"id": 2, "username": "alice", "custom_properties": {
            # 999 is a profile this backup does not describe at all.
            ALLOWED: [12, 11, 13, 999],
            "navOrder": ["channels", "m3u-legacy", "guide"],
            "hiddenNav": ["epg-old"],
        }},
        {"id": 3, "username": "bob", "custom_properties": {ALLOWED: [13]}},
        {"id": 4, "username": "carol", "custom_properties": {"navOrder": ["settings"]}},
        {"id": 5, "username": "dave", "custom_properties": {ALLOWED: None}},
    ]


async def _restore(client, *, is_dry_run=False, users=None, m3u_selected=True):
    """The M3U step then the USER step, sharing one report and remap (the restore's order)."""
    report = RestoreReport(is_dry_run=is_dry_run)
    ledger = RollbackLedger(restore_id="v24bg")
    remap = IdRemapTable()
    selected = {EntityType.USER} | ({EntityType.M3U_ACCOUNT} if m3u_selected else set())
    remap.record_run_scope(selected)
    accounts = [_archived_account()]
    if m3u_selected:
        await import_m3u_accounts(
            archive_accounts=accounts, client=client, selected=True, report=report,
            ledger=ledger, remap=remap, is_dry_run=is_dry_run, restore_profiles=True,
        )
    await import_users(
        archive_users=users if users is not None else _archived_users(),
        archive_m3u_accounts=accounts,
        client=client, selected=True, report=report, ledger=ledger, remap=remap,
        is_dry_run=is_dry_run,
    )
    return report, remap


def _profile_dest_ids(client):
    """Destination profile id by profile name, as the fake assigned them."""
    return {p["name"]: p["id"] for a in client.accounts.values() for p in a["profiles"]}


def _user_notes(report, username):
    marker = "'%s'" % username
    return [n for n in report.notes if marker in n and "password" not in n.lower()]


# --- allowed_m3u_profile_ids -------------------------------------------------


@pytest.mark.asyncio
async def test_profile_ids_are_remapped_to_the_destinations_profiles_by_name():
    client = FakeDispatcharr()
    await _restore(client)

    ids = _profile_dest_ids(client)
    alice = client.payload_of("alice")
    # Backup order kept; each source id replaced by the profile of the same
    # name on the destination. Never the source's 11/12.
    assert alice["custom_properties"][ALLOWED] == [ids["Second login"], ids["Provider Default"]]
    assert not {11, 12, 13, 999} & set(alice["custom_properties"][ALLOWED])


@pytest.mark.asyncio
async def test_an_unmatched_profile_is_dropped_and_named_by_account_and_profile():
    client = FakeDispatcharr()
    report, _ = await _restore(client)

    notes = " ".join(_user_notes(report, "alice"))
    assert "M3U account 'Provider', profile 'Broken'" in notes
    # The id the backup does not describe is counted, never printed.
    assert "1 M3U profile" in notes and "not described" in notes
    assert "999" not in notes


@pytest.mark.asyncio
async def test_a_list_with_no_match_left_restricts_the_user_to_no_profiles():
    """``[]`` is "no profiles" upstream; removing the key would mean "every profile"."""
    client = FakeDispatcharr()
    report, _ = await _restore(client)

    bob = client.payload_of("bob")
    assert ALLOWED in bob["custom_properties"]
    assert bob["custom_properties"][ALLOWED] == []
    assert any("no M3U profiles" in n for n in _user_notes(report, "bob"))


@pytest.mark.asyncio
async def test_an_absent_or_null_allowlist_is_forwarded_as_it_was():
    client = FakeDispatcharr()
    report, _ = await _restore(client)

    assert ALLOWED not in client.payload_of("carol")["custom_properties"]
    assert client.payload_of("dave")["custom_properties"][ALLOWED] is None
    assert _user_notes(report, "dave") == []


@pytest.mark.asyncio
async def test_a_malformed_allowlist_becomes_no_profiles_and_is_reported():
    """Dispatcharr 0.31+ refuses a non-list with 400 and reads one as "none" at play time."""
    client = FakeDispatcharr()
    users = [{"id": 9, "username": "erin", "custom_properties": {ALLOWED: "12,11"}}]
    report, _ = await _restore(client, users=users)

    assert client.payload_of("erin")["custom_properties"][ALLOWED] == []
    assert any("not a list" in n for n in _user_notes(report, "erin"))


@pytest.mark.asyncio
async def test_m3u_accounts_left_out_of_the_restore_are_named_as_the_cause():
    client = FakeDispatcharr()
    users = [{"id": 2, "username": "alice", "custom_properties": {ALLOWED: [12]}}]
    report, _ = await _restore(client, users=users, m3u_selected=False)

    assert client.payload_of("alice")["custom_properties"][ALLOWED] == []
    notes = " ".join(_user_notes(report, "alice"))
    assert "M3U account 'Provider', profile 'Second login'" in notes
    assert "M3U accounts were not part of this restore" in notes


@pytest.mark.asyncio
async def test_the_archive_record_is_not_mutated():
    users = _archived_users()
    await _restore(FakeDispatcharr(), users=users)
    assert users[0]["custom_properties"][ALLOWED] == [12, 11, 13, 999]
    assert users[0]["custom_properties"]["navOrder"] == ["channels", "m3u-legacy", "guide"]


# --- navOrder / hiddenNav ----------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_nav_entries_are_dropped_and_named():
    client = FakeDispatcharr()
    report, _ = await _restore(client)

    props = client.payload_of("alice")["custom_properties"]
    assert props["navOrder"] == ["channels", "guide"]
    assert props["hiddenNav"] == []
    assert client.payload_of("carol")["custom_properties"]["navOrder"] == ["settings"]
    notes = " ".join(_user_notes(report, "alice"))
    assert "'m3u-legacy'" in notes and "'epg-old'" in notes
    assert _user_notes(report, "carol") == []


@pytest.mark.asyncio
async def test_a_pre_021_destination_keeps_the_nav_entries():
    """The nav check arrived in Dispatcharr v0.21.0; an older one stores anything."""
    client = FakeDispatcharr(version="0.20.2")
    await _restore(client)

    props = client.payload_of("alice")["custom_properties"]
    assert props["navOrder"] == ["channels", "m3u-legacy", "guide"]
    # Profile ids are still remapped: they are ids whatever the version.
    assert 12 not in props[ALLOWED]


@pytest.mark.asyncio
async def test_an_undeterminable_version_applies_the_nav_check():
    client = FakeDispatcharr(version=RuntimeError("no version route"))
    await _restore(client)
    assert client.payload_of("alice")["custom_properties"]["navOrder"] == ["channels", "guide"]


def test_nav_filter_matches_upstream_validate_nav_array():
    from dbas.dispatcharr_validation import VALID_NAV_ITEM_IDS, filter_nav_array

    assert VALID_NAV_ITEM_IDS == frozenset({
        "channels", "vods", "sources", "guide", "dvr",
        "stats", "plugins", "integrations", "system", "settings",
    })
    assert filter_nav_array(["guide", "channels"]) == (["guide", "channels"], [])
    assert filter_nav_array(["guide", "Guide", 3, None]) == (["guide"], ["'Guide'", "3", "None"])
    assert filter_nav_array([]) == ([], [])
    # Not a list: upstream refuses the whole field, so it is left out.
    assert filter_nav_array("guide") == (None, ["'guide'"])
    # More than 50 items is refused; repeats of known ids collapse.
    kept, dropped = filter_nav_array(["guide"] * 60)
    assert kept == ["guide"] and dropped == []


def test_nav_entry_names_are_bounded_in_the_report():
    from dbas.dispatcharr_validation import filter_nav_array

    _, dropped = filter_nav_array(["x" * 500] + ["bad%d" % i for i in range(30)])
    assert len(dropped) == 31
    assert all(len(name) <= 50 for name in dropped)


# --- dry run -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_dry_run_reports_the_same_changes():
    preview_client, apply_client = FakeDispatcharr(), FakeDispatcharr()
    preview, _ = await _restore(preview_client, is_dry_run=True)
    applied, _ = await _restore(apply_client)

    assert preview_client.created_users == []
    for username in ("alice", "bob", "carol", "dave"):
        assert _user_notes(preview, username) == [
            n for n in _user_notes(applied, username) if "force-reset" not in n
        ]
    # The default and the second profile resolve on the preview too.
    assert not any("'Second login'" in n or "'Provider Default'" in n for n in preview.notes)


# --- orchestrator wiring --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_restore_hands_the_users_step_the_archived_m3u_accounts():
    accounts = [_archived_account()]
    plan = ImportPlan(manifest={"schema_version": 1}, categories=[
        PlanCategory(entity_type=EntityType.M3U_ACCOUNT, selected=False, entities=accounts),
        PlanCategory(entity_type=EntityType.USER, selected=True, entities=[]),
    ])
    seen = {}

    async def _capture(**kwargs):
        seen.update(kwargs)

    ctx = ApplyContext(plan=plan, client=FakeDispatcharr(), report=RestoreReport(is_dry_run=False),
                       ledger=RollbackLedger(restore_id="w"), remap=IdRemapTable())
    with patch("dbas.importers.users.import_users", side_effect=_capture):
        await _importer_step_builders()["users"](ctx)
    assert seen["archive_m3u_accounts"] == accounts
