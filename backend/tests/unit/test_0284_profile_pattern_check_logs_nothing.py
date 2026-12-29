"""Checking an M3U profile pattern logs no part of it (beads 56kbr, vo5br).

A profile's search pattern can hold a login: the restore fills the account's
own username and password back into it (56kbr), and a standard backup keeps any
other login typed into it (vo5br). Both check that the search pattern is a valid
regular expression before using it. ``safe_regex.compile`` logs a 50-character
excerpt of a pattern it refuses, so an invalid or oversize pattern put the
login into the log (CodeQL py/clear-text-logging-sensitive-data, PR #1292).
The check must log nothing about the pattern, whatever it holds.

Every login here is synthetic.
"""
import logging
import re

import pytest

import m3u_pattern_credentials as mpc
import safe_regex
from dbas import m3u_account_profiles as profiles
from dbas.m3u_account_profiles import plan_account_profiles

USER = "zz0284leakuser"
PASSWORD = "zz0284.Leak+Pw"
OTHER_LOGIN = "zz0284otherlogin"
SECRETS = (USER, PASSWORD, re.escape(PASSWORD), OTHER_LOGIN)


def _assert_nothing_logged(caplog):
    for record in caplog.records:
        text = record.getMessage()
        for secret in SECRETS:
            assert secret not in text, "a pattern check logged a login"


@pytest.fixture
def debug_caplog(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


# --- the restore plan (56kbr): patterns after the backup's login is filled in -


def _plan_with_search(search):
    archive = [
        {"id": 1, "name": "Default", "is_default": True, "max_streams": 1,
         "is_active": True, "search_pattern": "^(.*)$", "replace_pattern": "$1"},
        {"id": 2, "name": "Second login", "is_default": False, "max_streams": 1,
         "is_active": True, "search_pattern": search, "replace_pattern": "$1"},
    ]
    return plan_account_profiles(
        account_name="Provider",
        archive_profiles=archive,
        backup_login={"server_url": "http://provider.example.test", "username": USER,
                      "password": PASSWORD},
        destination_profiles=[profiles.synthesized_default_profile("Provider", 1)],
        destination_login=None,
    )


@pytest.mark.parametrize("tail", ["(unclosed", "x" * 300], ids=["invalid", "oversize"])
def test_the_restore_plan_checks_a_login_bearing_pattern_without_logging_it(
    debug_caplog, tail,
):
    search = "%s/%s/%s" % (mpc.PASSWORD_PLACEHOLDER, mpc.USERNAME_PLACEHOLDER, tail)
    plan = _plan_with_search(search)
    assert plan[1].invalid is not None
    _assert_nothing_logged(debug_caplog)


@pytest.mark.parametrize(
    "search",
    ["%s/%s/(unclosed" % (PASSWORD, USER), "%s/%s/" % (PASSWORD, USER) + "x" * 9000],
    ids=["invalid", "oversize"],
)
def test_the_pattern_problem_check_logs_nothing(debug_caplog, search):
    assert profiles._pattern_problem(search, "$1") is not None
    _assert_nothing_logged(debug_caplog)


# --- the backup redaction (vo5br): the redacted text keeps other logins ------


@pytest.mark.parametrize("tail", ["(unclosed", "x" * 9000], ids=["invalid", "oversize"])
def test_the_backup_redaction_checks_a_pattern_without_logging_it(debug_caplog, tail):
    search = "%s/%s/%s/%s" % (OTHER_LOGIN, USER, PASSWORD, tail)
    account = {"username": USER, "password": PASSWORD,
               "profiles": [{"name": "Alt", "search_pattern": search, "replace_pattern": "$1"}]}
    (out,) = mpc.redact_account_profile_patterns(account)["profiles"]
    assert out["search_pattern"] == mpc.PATTERN_WITHHELD
    _assert_nothing_logged(debug_caplog)


@pytest.mark.parametrize(
    "text",
    ["%s/%s/(unclosed" % (PASSWORD, OTHER_LOGIN), "%s/" % PASSWORD + "x" * 9000],
    ids=["invalid", "oversize"],
)
def test_the_search_pattern_parse_check_logs_nothing(debug_caplog, text):
    assert mpc._search_pattern_parses(text) is False
    _assert_nothing_logged(debug_caplog)


# --- the validator itself ----------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "max_len", "expected"),
    [("^(.*)$", 10, True), ("(unclosed", 100, False), ("x" * 11, 10, False), ("x" * 10, 10, True)],
)
def test_pattern_compiles_answers_without_logging(debug_caplog, pattern, max_len, expected):
    assert safe_regex.pattern_compiles(pattern, max_pattern_len=max_len) is expected
    assert debug_caplog.records == []
