"""An M3U account's own login inside its profiles' URL patterns (bead vo5br).

Dispatcharr applies an M3U account profile's ``search_pattern`` and
``replace_pattern`` to the synthetic URL
``{server}/live/{username}/{password}/1234.ts`` (upstream
``apps/m3u/credentials.py``) and to stream URLs
(``apps/proxy/live_proxy/url_utils.transform_url``). A profile that swaps one
login for another therefore holds the account's own username and password as
text inside a regex. A standard backup redacts credential-named fields only, so
those patterns carried the login in clear.

These tests pin the pure helpers in :mod:`m3u_pattern_credentials`: what the
backup writes in place of the login, and the inverse that puts the exact
original text back. All credentials here are synthetic.
"""
import re

import pytest

import m3u_pattern_credentials as mpc
import safe_regex
from credential_sentinel import REDACTION_SENTINEL
from obfuscate import _MIN_LITERAL_SWEEP_LENGTH

# Synthetic. The password carries regex metacharacters and URL-reserved
# characters on purpose.
USER = "zzm3uuser-vo5br"
PASSWORD = "zz.Pw+vo5br$(1)/?"


def _redact(text, username=USER, password=PASSWORD):
    return mpc.redact_pattern_credentials(text, username, password)


def _restore(text, username=USER, password=PASSWORD):
    return mpc.restore_pattern_credentials(text, username, password)


# --- the backup side --------------------------------------------------------


def test_the_raw_login_in_a_pattern_becomes_two_distinct_placeholders():
    original = "/live/%s/%s/" % (USER, PASSWORD)
    redacted = _redact(original)
    assert USER not in redacted
    assert PASSWORD not in redacted
    assert mpc.USERNAME_PLACEHOLDER in redacted
    assert mpc.PASSWORD_PLACEHOLDER in redacted
    assert mpc.USERNAME_PLACEHOLDER != mpc.PASSWORD_PLACEHOLDER


def test_a_pattern_without_the_login_is_returned_unchanged():
    assert _redact("^(.*)$") == "^(.*)$"
    assert _redact("$1") == "$1"


def test_the_regex_escaped_login_is_replaced_and_restores_to_the_same_escape():
    """A search pattern that escapes the password's metacharacters."""
    original = r"^(.*)/live/%s/%s/(.*)$" % (re.escape(USER), re.escape(PASSWORD))
    redacted = _redact(original)
    assert re.escape(PASSWORD) not in redacted
    assert re.escape(USER) not in redacted
    assert _restore(redacted) == original


def test_the_percent_encoded_login_is_replaced_and_restores_exactly():
    """A stream URL from a playlist can carry the password percent-encoded."""
    from urllib.parse import quote, quote_plus

    for encoded in (quote(PASSWORD, safe=""), quote_plus(PASSWORD)):
        original = "/live/x/%s/" % encoded
        redacted = _redact(original)
        assert encoded not in redacted
        assert _restore(redacted) == original


def test_every_form_has_its_own_placeholder():
    placeholders = list(mpc.PLACEHOLDERS)
    assert len(placeholders) == len(set(placeholders))
    for placeholder in placeholders:
        # Capitals, digits and underscores, starting and ending with ``__``:
        # literal in a regex and in a replacement template, inside a character
        # class or out, and a ``$`` or ``\`` before one never meets a digit.
        assert re.fullmatch(r"__[A-Z0-9_]+__", placeholder)
        assert placeholder != REDACTION_SENTINEL


def test_the_redacted_search_pattern_still_compiles():
    original = r"^(.*)/%s/%s/(\d+)\.ts$" % (re.escape(USER), re.escape(PASSWORD))
    redacted = _redact(original)
    safe_regex.compile(redacted, max_pattern_len=mpc.MAX_REDACTED_PATTERN_LENGTH)


def test_a_redaction_that_would_break_regex_syntax_withholds_the_whole_pattern():
    """The raw password text spans a group boundary in the pattern.

    Replacing it would leave an unbalanced ``(``. The pattern is withheld
    rather than shipped broken or shipped in clear.
    """
    password = "abcd)y"
    original = "x(abcd)y"
    profile = {"name": "Alt", "search_pattern": original, "replace_pattern": "$1"}
    account = {"username": "zz-someone", "password": password, "profiles": [profile]}
    (out,) = mpc.redact_account_profile_patterns(account)["profiles"]
    assert out["search_pattern"] == mpc.PATTERN_WITHHELD
    assert password not in str(out)


# --- the minimum length -----------------------------------------------------


def test_the_minimum_length_is_the_log_scrubbers_literal_floor():
    assert mpc.MIN_PATTERN_CREDENTIAL_LENGTH == _MIN_LITERAL_SWEEP_LENGTH


@pytest.mark.parametrize("short", ["", "a", "ab", "abc"])
def test_a_credential_shorter_than_the_floor_is_left_in_place(short):
    """Replacing ``a`` everywhere would destroy the pattern, not protect it."""
    text = "^(.*)/live/abc/a/(.*)$"
    assert _redact(text, username=short, password=short) == text


def test_none_and_the_sentinel_are_not_credentials():
    text = "/live/***REDACTED***/x/"
    assert _redact(text, username=None, password=REDACTION_SENTINEL) == text


def test_a_four_character_credential_is_replaced():
    assert _redact("/live/abcd/", username="abcd", password=None) == (
        "/live/%s/" % mpc.USERNAME_PLACEHOLDER
    )


# --- overlapping credentials ------------------------------------------------


def test_a_username_inside_the_password_leaves_no_fragment_of_the_password():
    username = "zzuser"
    password = "xx-zzuser-yy"
    original = "/live/%s/%s/ and %s" % (username, password, password)
    redacted = _redact(original, username, password)
    assert password not in redacted
    assert "xx-" not in redacted and "-yy" not in redacted
    assert _restore(redacted, username, password) == original


def test_a_password_inside_the_username_leaves_no_fragment_of_the_username():
    username = "zz-pass9-user"
    password = "pass9"
    original = "/live/%s/%s/" % (username, password)
    redacted = _redact(original, username, password)
    assert username not in redacted and password not in redacted
    assert "zz-" not in redacted
    assert _restore(redacted, username, password) == original


def test_a_partial_overlap_protects_the_password():
    """The username's tail is the password's head, and the username is longer.

    Longest-first alone would replace the username and leave ``cd9`` of the
    password behind; the password wins the overlap instead.
    """
    username, password = "zz-userab", "abcd9"
    redacted = _redact("zz-userabcd9", username, password)
    assert "cd9" not in redacted
    assert redacted == "zz-user" + mpc.PASSWORD_PLACEHOLDER
    assert _restore(redacted, username, password) == "zz-userabcd9"


def test_a_username_equal_to_the_password_restores_from_the_password():
    redacted = _redact("/live/same9/same9/", username="same9", password="same9")
    assert "same9" not in redacted
    assert _restore(redacted, "same9", "same9") == "/live/same9/same9/"


# --- the restore side -------------------------------------------------------


@pytest.mark.parametrize(
    "original",
    [
        "/live/%s/%s/" % (USER, PASSWORD),
        r"^(.*)/%s/%s/(.*)$" % (re.escape(USER), re.escape(PASSWORD)),
        "$1/" + PASSWORD + "\\" + USER,
        PASSWORD + PASSWORD,
        "__" + PASSWORD + "__RE__",
    ],
)
def test_a_round_trip_reproduces_the_original_text_exactly(original):
    assert _restore(_redact(original)) == original


def test_a_rotated_password_is_written_into_the_pattern():
    """Re-entered values go in, so the profile works with the new login."""
    redacted = _redact("/live/%s/%s/" % (USER, PASSWORD))
    assert _restore(redacted, USER, "zz-new-pw") == "/live/%s/zz-new-pw/" % USER


@pytest.mark.parametrize("missing", [None, "", REDACTION_SENTINEL])
def test_restore_refuses_when_a_needed_credential_is_unavailable(missing):
    redacted = _redact("/live/%s/%s/" % (USER, PASSWORD))
    assert _restore(redacted, USER, missing) is None
    assert _restore(redacted, missing, PASSWORD) is None


def test_restore_needs_only_the_credentials_the_pattern_uses():
    redacted = _redact("/live/x/%s/" % PASSWORD)
    assert _restore(redacted, None, PASSWORD) == "/live/x/%s/" % PASSWORD


def test_a_withheld_pattern_never_restores():
    assert _restore(mpc.PATTERN_WITHHELD) is None


def test_a_pattern_from_an_older_backup_restores_unchanged():
    """No placeholder: the text is returned as it is, credentials or not."""
    old = "/live/%s/%s/" % (USER, PASSWORD)
    assert _restore(old, None, None) == old
    assert not mpc.pattern_has_placeholder(old)


# --- whole accounts ---------------------------------------------------------


def _account(**over):
    account = {
        "name": "zz-provider",
        "username": USER,
        "password": PASSWORD,
        "profiles": [
            {"id": 1, "name": "Default", "is_default": True,
             "search_pattern": "^(.*)$", "replace_pattern": "$1"},
            {"id": 2, "name": "Second login", "is_default": False,
             "search_pattern": "/%s/%s/" % (USER, PASSWORD),
             "replace_pattern": "/zz-alt-user/zz-alt-pw/"},
        ],
    }
    account.update(over)
    return account


def test_an_account_copy_has_its_login_replaced_and_the_input_is_not_mutated():
    account = _account()
    out = mpc.redact_account_profile_patterns(account)
    default, second = out["profiles"]
    assert default["search_pattern"] == "^(.*)$"
    assert second["search_pattern"] == "/%s/%s/" % (
        mpc.USERNAME_PLACEHOLDER, mpc.PASSWORD_PLACEHOLDER,
    )
    # A login ECM does not know stays as it is (the accepted residual).
    assert second["replace_pattern"] == "/zz-alt-user/zz-alt-pw/"
    assert account["profiles"][1]["search_pattern"] == "/%s/%s/" % (USER, PASSWORD)


@pytest.mark.parametrize("bad", [None, "text", 3, {"_warning": "x"}])
def test_an_account_of_an_unexpected_shape_is_returned_as_it_is(bad):
    assert mpc.redact_account_profile_patterns(bad) is bad


def test_resolving_a_payload_puts_the_login_back_when_the_payload_has_it():
    redacted = mpc.redact_account_profile_patterns(_account())
    resolved, unresolved = mpc.resolve_profile_pattern_placeholders(
        {**redacted, "username": USER, "password": PASSWORD}
    )
    assert resolved["profiles"][1]["search_pattern"] == "/%s/%s/" % (USER, PASSWORD)
    assert unresolved == []


def test_resolving_without_the_login_drops_the_patterns_and_names_the_profile():
    redacted = mpc.redact_account_profile_patterns(_account())
    payload = {k: v for k, v in redacted.items() if k not in ("username", "password")}
    resolved, unresolved = mpc.resolve_profile_pattern_placeholders(payload)
    second = resolved["profiles"][1]
    assert "search_pattern" not in second
    # The other pattern held no placeholder and is kept.
    assert second["replace_pattern"] == "/zz-alt-user/zz-alt-pw/"
    assert resolved["profiles"][0]["search_pattern"] == "^(.*)$"
    assert unresolved == ["Second login"]
    assert not any(
        mpc.pattern_has_placeholder(value)
        for profile in resolved["profiles"]
        for value in profile.values()
        if isinstance(value, str)
    )


def test_the_log_scrubber_already_masks_the_login_in_a_logged_pattern():
    """``get_m3u_accounts`` registers the account (profiles included) with the
    scrubber, so a pattern quoted in a log line loses the login too. Only the
    value forms are checked; the scrubber's own rules are its tests' business."""
    import log_utils

    username = "zz-scrub-user-vo5br"
    password = "zz-scrub.pw-vo5br"
    log_utils.register_sensitive_values_from_object(
        _account(username=username, password=password)
    )
    line = "profile pattern /%s/%s/ did not match" % (username, password)
    scrubbed = log_utils._redact_persistent_string(line)
    assert username not in scrubbed
    assert password not in scrubbed


def test_resolving_a_payload_from_an_older_backup_changes_nothing():
    payload = {"name": "zz", "profiles": [{"name": "P", "search_pattern": "/u1/p1/"}]}
    resolved, unresolved = mpc.resolve_profile_pattern_placeholders(payload)
    assert resolved == payload
    assert unresolved == []
