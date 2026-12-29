"""A known credential value is swept before the debug-bundle URL rules cut it.

Bead ``enhancedchannelmanager-ezpzc``, the debug-bundle twin of
``enhancedchannelmanager-bj3ns``. ``obfuscate_text`` ran the URL rules first and
swept the supplied credential values last. A password such as
``Ab&x=Zq9secret`` in a query string was masked by the credential-named query
rule only up to the ``&``; a value with a space was cut where ``_URL_RE``
stops; a value with ``/`` in the userinfo left its tail. The sweep then no
longer found the whole value. ``obfuscate_text`` and ``obfuscate_url`` now
sweep the supplied values first.

The values are synthetic and patterned (docs/pytest_conventions.md); each
holds one of the characters a URL rule treats as a boundary.
"""
import re
from urllib.parse import urlsplit

import pytest

from obfuscate import obfuscate_text, obfuscate_url

VALUES = {
    "ampersand-equals": "Ab&x=Zq9ezpzcK",
    "percent": "Pq%41rT9ezpzcM",
    "slash": "Lm/n0Ov8ezpzcR",
    "spaces": "Hj k7 Tz9ezpzcW",
}
# Every piece of a value between its boundary characters, so a value cut in
# two at a boundary is caught by the piece left behind.
PIECE_SPLIT_RE = re.compile(r"[&=%/ ]")

URL_CONTEXTS = ("query", "status-error", "userinfo", "xc-path")
TEXT_CONTEXTS = URL_CONTEXTS + ("key-value", "bare")


def _pieces(value):
    return [piece for piece in PIECE_SPLIT_RE.split(value) if len(piece) >= 2]


def _contexts(value):
    return {
        "query": f"http://ezpzc-provider.example/get.php?username=ezpzcuser&password={value}&type=m3u",
        "status-error": (
            "Client error '401 Unauthorized' for url "
            f"'http://ezpzc-provider.example/player_api.php?username=ezpzcuser&password={value}'"
        ),
        "userinfo": f"http://ezpzcuser:{value}@ezpzc-provider.example/xmltv.php",
        "xc-path": f"http://ezpzc-provider.example/live/ezpzcuser/{value}/1.ts",
        "key-value": f"login failed password={value} retry",
        "bare": f"provider rejected {value} for ezpzcuser",
    }


def _assert_fully_redacted(out, value):
    leftovers = [piece for piece in _pieces(value) if piece in out]
    assert leftovers == [], f"value pieces left in {out!r}"


TEXT_CASES = [(name, context) for name in VALUES for context in TEXT_CONTEXTS]
URL_CASES = [(name, context) for name in VALUES for context in URL_CONTEXTS]


@pytest.mark.parametrize(
    "name,context", TEXT_CASES, ids=[f"{n}-{c}" for n, c in TEXT_CASES]
)
def test_obfuscate_text_removes_the_whole_secret(name, context):
    value = VALUES[name]
    out = obfuscate_text(_contexts(value)[context], secrets=frozenset({value}))
    _assert_fully_redacted(out, value)


@pytest.mark.parametrize(
    "name,context", TEXT_CASES, ids=[f"{n}-{c}" for n, c in TEXT_CASES]
)
def test_obfuscate_text_removes_the_whole_identity(name, context):
    value = VALUES[name]
    out = obfuscate_text(_contexts(value)[context], identities=frozenset({value}))
    _assert_fully_redacted(out, value)


@pytest.mark.parametrize(
    "name,context", URL_CASES, ids=[f"{n}-{c}" for n, c in URL_CASES]
)
def test_obfuscate_url_removes_the_whole_secret(name, context):
    value = VALUES[name]
    url = _contexts(value)[context]
    if context == "status-error":
        url = url.split("'")[1]
    _assert_fully_redacted(obfuscate_url(url, secrets=frozenset({value})), value)


def test_the_example_from_the_bead_no_longer_leaves_its_tail():
    out = obfuscate_text(
        "Client error '401 Unauthorized' for url "
        "'http://ezpzc-provider.example/get.php?username=ezpzcuser&password=Ab&x=Zq9secret'",
        secrets=frozenset({"Ab&x=Zq9secret"}),
    )
    assert "Zq9secret" not in out
    assert "***REDACTED***" in out


def test_the_host_is_still_replaced_after_the_sweep():
    out = obfuscate_text(
        "GET http://ezpzcuser:Ab&x=Zq9ezpzcK@10.20.30.40:8080/get.php failed",
        secrets=frozenset({"Ab&x=Zq9ezpzcK"}),
    )
    assert "10.20.30.40" not in out
    assert urlsplit(out.split()[1]).netloc == "example.com:80"


# ``redact_media_diagnostic`` (the Emby, Plex and Jellyfin log redactor) swept
# process-registered values after ``obfuscate_text`` and the header sweep,
# with the same result. It now sweeps them first, as ``redact_log_diagnostic``
# has since bj3ns.
MEDIA_CASES = [(name, context) for name in VALUES for context in ("query", "key-value", "bare")]


@pytest.fixture
def registered_values():
    import log_utils

    log_utils._reset_sensitive_values_for_tests()
    log_utils.register_sensitive_values(*VALUES.values())
    yield
    log_utils._reset_sensitive_values_for_tests()


@pytest.mark.parametrize(
    "name,context", MEDIA_CASES, ids=[f"{n}-{c}" for n, c in MEDIA_CASES]
)
def test_media_diagnostic_removes_the_whole_registered_value(registered_values, name, context):
    from media_connection_errors import redact_media_diagnostic

    value = VALUES[name]
    out = redact_media_diagnostic(_contexts(value)[context], "ezpzc-media-key")
    _assert_fully_redacted(out, value)
