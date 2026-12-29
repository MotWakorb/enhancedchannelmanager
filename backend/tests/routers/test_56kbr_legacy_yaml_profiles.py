"""The legacy YAML restore writes M3U account profiles (bead 56kbr).

The YAML export carries each account's ``profiles`` (Dispatcharr nests them in
the account list). ``_restore_m3u_accounts`` deletes every account and recreates
them, so each account is one this restore created: its login is the backup's,
and the profiles follow the same plan as the DBAS restore. Results are warnings,
by account and profile name. Every login is synthetic.
"""
import asyncio
import json
import re
from unittest.mock import patch

import httpx

import m3u_pattern_credentials as mpc
from credential_sentinel import REDACTION_SENTINEL
from routers import backup as backup_mod

USER = "zz56kbr-yaml-user"
PASSWORD = "zz56kbr.yaml+Pw(3)"
ALT = "zz56kbr-yaml-alt/zz56kbr-yaml-alt-secret"
SEARCH = r"^(.*)/live/%s/%s/(.*)$" % (re.escape(USER), re.escape(PASSWORD))
REPLACE = "$1/live/%s/$2" % ALT


class FakeDispatcharr:
    def __init__(self, refuse=None, profiles_in_create=True):
        self.calls = []
        self.refuse = refuse
        self.profiles_in_create = profiles_in_create
        self.next_id = 200

    async def get_m3u_accounts(self):
        return []

    async def create_m3u_account(self, payload):
        self.next_id += 1
        aid = self.next_id
        self.calls.append(("create_account", payload.get("name")))
        default = {"id": aid + 1000, "name": "%s Default" % payload["name"], "is_default": True,
                   "max_streams": 0, "is_active": True, "search_pattern": "^(.*)$", "replace_pattern": "$1"}
        self.default = default
        account = {"id": aid, "name": payload["name"]}
        if self.profiles_in_create:
            account["profiles"] = [default]
        return account

    async def get_m3u_profiles(self, account_id):
        self.calls.append(("get_profiles", account_id))
        return [self.default]

    async def create_m3u_profile(self, account_id, body):
        self.calls.append(("create_profile", account_id, dict(body)))
        if self.refuse is not None:
            raise self.refuse
        return {"id": 999, **body}

    async def update_m3u_profile(self, account_id, profile_id, body):
        self.calls.append(("update_profile", account_id, profile_id, dict(body)))
        return {"id": profile_id, **body}


def _item(*, with_login=True, extra=None):
    profiles = [
        {"id": 1, "name": "Provider Default", "is_default": True, "max_streams": 2, "is_active": True,
         "search_pattern": "^(.*)$", "replace_pattern": "$1"},
        {"id": 2, "name": "Second login", "is_default": False, "max_streams": 3, "is_active": True,
         "search_pattern": SEARCH, "replace_pattern": REPLACE},
    ] + (extra or [])
    item = {"id": 9, "name": "Provider", "account_type": "XC",
            "server_url": "http://provider.example.test:8080",
            "username": USER, "password": PASSWORD, "profiles": profiles}
    if not with_login:
        item = mpc.redact_account_profile_patterns(item)
        item["username"] = item["password"] = REDACTION_SENTINEL
    return item


def _run(client, items):
    with patch.object(backup_mod, "get_client", return_value=client):
        return asyncio.new_event_loop().run_until_complete(backup_mod._restore_m3u_accounts(items))


def test_a_yaml_restore_with_the_login_recreates_the_extra_profile():
    client = FakeDispatcharr()
    result = _run(client, [_item()])
    (create,) = [c for c in client.calls if c[0] == "create_profile"]
    assert create[2] == {"name": "Second login", "max_streams": 3, "is_active": True,
                         "search_pattern": SEARCH, "replace_pattern": REPLACE}
    assert result["warnings"] == []


def test_the_profiles_are_read_when_the_create_response_lacks_them():
    client = FakeDispatcharr(profiles_in_create=False)
    _run(client, [_item()])
    assert any(c[0] == "get_profiles" for c in client.calls)
    assert any(c[0] == "create_profile" for c in client.calls)


def test_a_standard_yaml_names_the_profile_and_sends_no_placeholder():
    client = FakeDispatcharr()
    result = _run(client, [_item(with_login=False)])
    sent = json.dumps(client.calls)
    assert not mpc.pattern_has_placeholder(sent)
    assert not [c for c in client.calls if c[0] == "create_profile"]
    assert any("M3U account 'Provider', profile 'Second login'" in w for w in result["warnings"])
    assert not mpc.pattern_has_placeholder(json.dumps(result))


def test_an_invalid_pattern_is_a_named_warning_and_not_sent():
    broken = {"id": 3, "name": "Broken", "is_default": False, "max_streams": 1, "is_active": True,
              "search_pattern": "^(unclosed", "replace_pattern": "$1"}
    client = FakeDispatcharr()
    result = _run(client, [_item(extra=[broken])])
    assert [c[2]["name"] for c in client.calls if c[0] == "create_profile"] == ["Second login"]
    assert any("profile 'Broken'" in w and "not a valid regular expression" in w for w in result["warnings"])


def test_a_refused_profile_is_a_warning_without_the_pattern():
    request = httpx.Request("POST", "http://dispatcharr.test/api/m3u/accounts/1/profiles/")
    response = httpx.Response(400, json={"replace_pattern": [REPLACE]}, request=request)
    client = FakeDispatcharr(refuse=httpx.HTTPStatusError("400", request=request, response=response))
    result = _run(client, [_item()])
    (warning,) = result["warnings"]
    assert "profile 'Second login'" in warning
    for secret in (USER, PASSWORD, ALT, SEARCH, REPLACE):
        assert secret not in warning
