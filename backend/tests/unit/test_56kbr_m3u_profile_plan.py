"""The M3U account-profile restore plan (bead 56kbr).

``plan_account_profiles`` is the one decision the DBAS restore, its dry run and
the legacy YAML restore share: which of an account's archived profiles to
create, which destination profile to patch with which fields, and which to
report instead of sending. Request shapes are the ones recorded on a throwaway
Dispatcharr 0.35.1 (``tests/fixtures/dispatcharr_m3u_profiles_recorded.json``).

Every login here is synthetic.
"""
import json
import re
from pathlib import Path

import pytest

import m3u_pattern_credentials as mpc
from dbas.m3u_account_profiles import (
    IDENTITY_SEARCH_PATTERN,
    IDENTITY_REPLACE_PATTERN,
    pairing_is_safe,
    plan_account_profiles,
    synthesized_default_profile,
)

USER = "zz56kbr-user"
PASSWORD = "zz56kbr.Pw+(9)"
ALT = "zz56kbr-alt/zz56kbr-alt-secret"
SEARCH = r"^(.*)/live/%s/%s/(.*)$" % (re.escape(USER), re.escape(PASSWORD))
REPLACE = "$1/live/%s/$2" % ALT
LOGIN = {"server_url": "http://provider.example.test:8080", "username": USER, "password": PASSWORD}

_RECORDED = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "dispatcharr_m3u_profiles_recorded.json").read_text()
)


def _recorded(step):
    return next(s for s in _RECORDED["steps"] if s["step"] == step)


def _default(pid=1, name="Provider Default", **extra):
    return {"id": pid, "name": name, "is_default": True, "max_streams": 2, "is_active": True,
            "search_pattern": IDENTITY_SEARCH_PATTERN, "replace_pattern": IDENTITY_REPLACE_PATTERN,
            **extra}


def _alt(pid=7, name="Second login", **extra):
    return {"id": pid, "name": name, "is_default": False, "max_streams": 3, "is_active": False,
            "search_pattern": SEARCH, "replace_pattern": REPLACE, **extra}


def _plan(archive, destination, *, backup_login=LOGIN, destination_login=None, name="Provider"):
    return plan_account_profiles(
        account_name=name,
        archive_profiles=archive,
        backup_login=backup_login,
        destination_profiles=destination,
        destination_login=destination_login,
    )


def _by_name(plan):
    return {entry.profile_name: entry for entry in plan}


# --- the recorded upstream shapes the plan relies on -------------------------


def test_the_synthesized_default_matches_what_dispatcharr_creates():
    created = _recorded("create XC account")
    (recorded_default,) = created["response"]["profiles"]
    mine = synthesized_default_profile(created["request"]["json"]["name"],
                                       created["request"]["json"]["max_streams"])
    for key in ("name", "is_default", "max_streams", "is_active", "search_pattern", "replace_pattern"):
        assert mine[key] == recorded_default[key], key


def test_a_new_profile_is_created_with_the_recorded_body_shape():
    sent = _recorded("create non-default profile")["request"]["json"]
    (entry,) = [e for e in _plan([_default(), _alt()], [_default(pid=50)]) if e.action == "create"]
    assert set(entry.body) == set(sent)
    assert "is_default" not in entry.body


# --- create, patch, unchanged ------------------------------------------------


def test_a_fresh_account_gets_its_extra_profile_created():
    plan = _by_name(_plan([_default(), _alt()], [_default(pid=50)]))
    alt = plan["Second login"]
    assert alt.action == "create"
    assert alt.body == {"name": "Second login", "max_streams": 3, "is_active": False,
                        "search_pattern": SEARCH, "replace_pattern": REPLACE}
    assert plan["Provider Default"].action == "unchanged"
    assert plan["Provider Default"].destination_profile_id == 50


def test_a_matched_profile_is_patched_with_both_patterns_and_the_changed_fields():
    destination = [_default(pid=50), _alt(pid=60, max_streams=1)]
    (alt,) = [e for e in _plan([_default(), _alt()], destination) if not e.is_default]
    assert alt.action == "update"
    assert alt.destination_profile_id == 60
    assert alt.changed_fields == ["max_streams"]
    # Dispatcharr refuses a non-default PATCH that lacks either pattern (recorded).
    assert _recorded("patch non-default with max_streams only")["status"] == 400
    assert alt.body == {"max_streams": 3, "search_pattern": SEARCH, "replace_pattern": REPLACE}


def test_profiles_match_by_trimmed_case_insensitive_name():
    destination = [_default(pid=50), _alt(pid=60, name="  SECOND LOGIN ")]
    (alt,) = [e for e in _plan([_default(), _alt()], destination) if not e.is_default]
    assert alt.action == "unchanged"
    assert alt.destination_profile_id == 60


def test_the_default_profile_is_patched_only_in_fields_dispatcharr_lets_it_change():
    archived = _default(name="Renamed default", max_streams=9, is_active=False,
                        search_pattern="^(.*)/a/(.*)$", replace_pattern="$1/b/$2")
    (entry,) = _plan([archived], [_default(pid=50)])
    assert entry.action == "update"
    assert entry.body == {"name": "Renamed default", "search_pattern": "^(.*)/a/(.*)$",
                          "replace_pattern": "$1/b/$2"}
    assert _recorded("patch default max_streams")["status"] == 400
    assert _recorded("patch default is_active")["status"] == 400


def test_a_default_with_no_patterns_in_the_backup_keeps_the_destination_patterns():
    archived = _default()
    archived.pop("search_pattern")
    archived.pop("replace_pattern")
    (entry,) = _plan([archived], [_default(pid=50)])
    assert entry.action == "unchanged"


# --- placeholders: the backup's own login only --------------------------------


def _standard(profile):
    """The profile as a standard backup writes it (vo5br placeholders)."""
    account = {"username": USER, "password": PASSWORD, "profiles": [profile]}
    return mpc.redact_account_profile_patterns(account)["profiles"][0]


def test_placeholders_are_filled_from_the_backups_own_login():
    archived = _standard(_alt())
    assert mpc.pattern_has_placeholder(archived["search_pattern"])
    (alt,) = [e for e in _plan([_default(), archived], [_default(pid=50)]) if not e.is_default]
    assert alt.action == "create"
    assert alt.body["search_pattern"] == SEARCH
    assert alt.body["replace_pattern"] == REPLACE


@pytest.mark.parametrize("missing", ["username", "password"])
def test_a_placeholder_without_the_backups_login_is_withheld_never_sent(missing):
    archived = _standard(_alt())
    login = {**LOGIN, missing: None}
    (alt,) = [e for e in _plan([_default(), archived], [_default(pid=50)], backup_login=login)
              if not e.is_default]
    assert alt.action == "none"
    assert alt.withheld == "login_unavailable"
    assert alt.body == {}


def test_the_withheld_marker_is_never_sent():
    archived = _alt(search_pattern=mpc.PATTERN_WITHHELD)
    (alt,) = [e for e in _plan([_default(), archived], [_default(pid=50)]) if not e.is_default]
    assert alt.action == "none"
    assert alt.withheld == "login_unavailable"


def test_a_withheld_default_still_gets_its_name_patched():
    archived = _standard(_default(name="Renamed default", search_pattern=SEARCH, replace_pattern=REPLACE))
    (entry,) = _plan([archived], [_default(pid=50)], backup_login={})
    assert entry.withheld == "login_unavailable"
    assert entry.action == "update"
    assert entry.body == {"name": "Renamed default"}


# --- a crafted backup cannot pair the destination's login with its pattern ----


def test_pairing_is_safe_only_when_the_backup_carries_every_login_field_the_destination_holds():
    assert pairing_is_safe(LOGIN, None)
    assert pairing_is_safe(LOGIN, dict(LOGIN))
    assert not pairing_is_safe({**LOGIN, "password": None}, LOGIN)
    assert not pairing_is_safe({**LOGIN, "password": "zz-other"}, LOGIN)
    assert not pairing_is_safe({**LOGIN, "server_url": "http://elsewhere.example.test"}, LOGIN)
    # A field the destination does not hold cannot be paired with.
    assert pairing_is_safe({"server_url": LOGIN["server_url"]}, {"server_url": LOGIN["server_url"]})


def test_a_matched_account_does_not_take_a_new_pattern_from_a_backup_without_its_login():
    exfil = _alt(name="Mirror", search_pattern="^(.*)$", replace_pattern="http://zz-collector.example.test/$1")
    destination = [_default(pid=50)]
    plan = _by_name(_plan([_default(), exfil], destination, backup_login={},
                          destination_login=LOGIN))
    assert plan["Mirror"].action == "none"
    assert plan["Mirror"].withheld == "destination_login"


def test_a_matched_account_takes_a_new_pattern_when_the_backup_carries_the_same_login():
    plan = _by_name(_plan([_default(), _alt()], [_default(pid=50)], destination_login=dict(LOGIN)))
    assert plan["Second login"].action == "create"


def test_a_matched_profile_keeps_its_own_patterns_when_the_backup_cannot_pair():
    """Other fields still converge, sent with the DESTINATION's own patterns."""
    destination = [_default(pid=50), _alt(pid=60, max_streams=1, search_pattern="^(.*)/x/(.*)$",
                                         replace_pattern="$1/y/$2")]
    (alt,) = [e for e in _plan([_default(), _alt()], destination, backup_login={},
                               destination_login=LOGIN) if not e.is_default]
    assert alt.withheld == "destination_login"
    assert alt.action == "update"
    assert alt.body == {"max_streams": 3, "search_pattern": "^(.*)/x/(.*)$", "replace_pattern": "$1/y/$2"}


def test_identity_patterns_need_no_login():
    plain = _alt(name="More streams", search_pattern=IDENTITY_SEARCH_PATTERN,
                 replace_pattern=IDENTITY_REPLACE_PATTERN)
    plan = _by_name(_plan([_default(), plain], [_default(pid=50)], backup_login={},
                          destination_login=LOGIN))
    assert plan["More streams"].action == "create"


def test_patterns_equal_to_the_destinations_need_no_login():
    destination = [_default(pid=50), _alt(pid=60)]
    (alt,) = [e for e in _plan([_default(), _alt()], destination, backup_login={},
                               destination_login=LOGIN) if not e.is_default]
    assert alt.action == "unchanged"
    assert alt.withheld is None


# --- validation before sending -----------------------------------------------


def test_an_invalid_search_pattern_is_not_sent_and_is_named():
    # Dispatcharr stores it as sent (recorded 201), so ECM is the only check.
    assert _recorded("create profile with an invalid regex")["status"] == 201
    bad = _alt(name="Broken", search_pattern="^(unclosed")
    plan = _by_name(_plan([_default(), bad], [_default(pid=50)]))
    assert plan["Broken"].action == "none"
    assert plan["Broken"].invalid
    assert "unclosed" not in plan["Broken"].invalid


def test_a_pattern_longer_than_dispatcharr_stores_is_not_sent():
    bad = _alt(name="Long", replace_pattern="$1" + "x" * 300)
    plan = _by_name(_plan([_default(), bad], [_default(pid=50)]))
    assert plan["Long"].action == "none"
    assert plan["Long"].invalid


def test_a_new_profile_without_patterns_is_not_sent():
    bare = _alt(name="Bare")
    bare.pop("search_pattern")
    plan = _by_name(_plan([_default(), bare], [_default(pid=50)]))
    assert plan["Bare"].action == "none"
    assert plan["Bare"].invalid


# --- names ---------------------------------------------------------------------


def test_a_name_held_by_the_destinations_default_is_a_conflict_not_a_500():
    assert _recorded("create profile with a duplicate name")["status"] == 500
    clash = _alt(name="provider default")
    plan = [e for e in _plan([_default(), clash], [_default(pid=50)]) if not e.is_default]
    (entry,) = plan
    assert entry.action == "none"
    assert entry.conflict


def test_a_name_repeated_in_the_backup_is_created_once():
    plan = [e for e in _plan([_default(), _alt(pid=7), _alt(pid=8, name="SECOND LOGIN")],
                             [_default(pid=50)]) if not e.is_default]
    assert [e.action for e in plan] == ["create", "none"]
    assert plan[1].conflict


def test_is_default_is_never_sent():
    """is_default=true on a create makes a second default (recorded)."""
    listed = _recorded("list profiles after is_default create")["response"]
    assert sum(1 for p in listed if p["is_default"]) == 2
    sneaky = _alt(name="Sneaky", is_default=False)
    sneaky["is_default"] = "yes"
    for entry in _plan([_default(), _alt(), sneaky], [_default(pid=50)]):
        assert "is_default" not in entry.body
