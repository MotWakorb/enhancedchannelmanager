"""``upstream_error_detail`` keeps the HTTP status and names the real upstream
(enhancedchannelmanager-rd8k1, finding S8-6 of f88y3.18).

Two defects in the safe mapping that task history, restore reports and the
pipeline execution log store:

* a body with a safe message came back as the message alone, so the stored
  text lost the HTTP status;
* every status was worded as Dispatcharr's, so an ACME refusal or any other
  upstream's error read "Dispatcharr rejected the request".

Now every detail starts with a fixed sentence naming the upstream and the
status, followed by the scrubbed message when there is one. The upstream is
named only from ECM's own code (a request the Dispatcharr client made, or the
fixed prefix of a hand-built client error), never from foreign text. The
f88y3 rule still holds: no raw exception or body text is kept.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from config import DispatcharrSettings
from dispatcharr_client import (
    UPSTREAM_NAME_EXTENSION,
    DispatcharrClient,
    upstream_error_detail,
)
from log_utils import stored_exception_text

XC_USER = "synthetic-xc-user-rd8k1-41c2"
XC_PASS = "synthetic-xc-pass-rd8k1-9e07"
PROVIDER_URL = f"http://synthetic-provider-rd8k1.invalid/get.php?username={XC_USER}&password={XC_PASS}"
INTERNAL_URL = "http://dispatcharr-rd8k1.internal:9191"
API_KEY = "test-only-rd8k1-api-key-7f1d20c9ab"
SECRETS = (XC_USER, XC_PASS, "synthetic-provider-rd8k1", "dispatcharr-rd8k1")


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {text!r}"


def _real_client(status: int, body) -> DispatcharrClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    client = DispatcharrClient(
        DispatcharrSettings(url=INTERNAL_URL, auth_method="api_key", api_key=API_KEY)
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


async def _real_error(method: str, *args, status: int, body) -> Exception:
    client = _real_client(status, body)
    try:
        await getattr(client, method)(*args)
    except Exception as exc:  # noqa: BLE001 - the exception is the fixture
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError(f"{method} did not raise")


def _foreign_status_error(status: int, body: str, url: str = "https://api.example.invalid/x") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


# ---------------------------------------------------------------------------
# The status is kept beside the message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dispatcharr_status_error_keeps_status_and_message():
    """A raise_for_status call through the real client (httpx.HTTPStatusError)."""
    error = await _real_error(
        "delete_channel", 5, status=409, body={"detail": f"Channel is in use by {PROVIDER_URL}"},
    )
    assert isinstance(error, httpx.HTTPStatusError)

    detail = upstream_error_detail(error)

    assert detail == "Dispatcharr reported a conflict (HTTP 409): Channel is in use by [URL omitted]"
    _assert_clean(detail)


@pytest.mark.asyncio
async def test_a_dispatcharr_hand_built_error_keeps_status_and_message():
    """The ``"Channel creation failed: <status> - <body>"`` shape."""
    error = await _real_error(
        "create_channel", {"name": ""}, status=400,
        body={"name": ["This field may not be blank."], "url": [f"Bad {PROVIDER_URL}"]},
    )
    assert str(error).startswith("Channel creation failed: 400 - ")

    detail = upstream_error_detail(error)

    assert detail == (
        "Dispatcharr rejected the request (HTTP 400): "
        "name: This field may not be blank. url: Bad [URL omitted]"
    )
    _assert_clean(detail)


def test_a_wrapped_hand_built_error_is_still_named_dispatcharr():
    error = Exception('Restore failed: Stream creation failed: 422 - {"name": ["Too long."]}')

    assert upstream_error_detail(error) == "Dispatcharr rejected the request (HTTP 422): name: Too long."


@pytest.mark.asyncio
async def test_a_body_with_nothing_safe_is_the_fixed_sentence_alone():
    error = await _real_error("delete_channel", 5, status=502, body=f"<html>{PROVIDER_URL}</html>")

    assert upstream_error_detail(error) == "Dispatcharr returned an error (HTTP 502)."


@pytest.mark.asyncio
async def test_a_withheld_credential_message_keeps_the_status():
    error = await _real_error(
        "create_channel", {"name": "x"}, status=400, body={"password": [f"{XC_PASS} is wrong"]},
    )

    detail = upstream_error_detail(error)

    assert detail == "Dispatcharr rejected the request (HTTP 400): password: Dispatcharr rejected this value."
    _assert_clean(detail)


# ---------------------------------------------------------------------------
# The upstream is named by what it is
# ---------------------------------------------------------------------------


def test_an_acme_refusal_is_not_called_dispatcharr():
    """ACME's error is a Python dict repr, not JSON: the fixed sentence only."""
    error = Exception(
        "ACME request failed: 400 - {'type': 'urn:ietf:params:acme:error:badNonce', "
        f"'detail': 'see {PROVIDER_URL}'}}"
    )

    detail = upstream_error_detail(error)

    assert detail == "The ACME certificate authority rejected the request (HTTP 400)."
    _assert_clean(detail)


def test_an_acme_json_refusal_keeps_its_message_under_its_own_name():
    error = Exception(
        'ACME request failed: 403 - {"type": "urn:ietf:params:acme:error:unauthorized", '
        '"detail": "Account is deactivated"}'
    )

    assert upstream_error_detail(error) == (
        "The ACME certificate authority refused the request (HTTP 403): "
        "type: urn:ietf:params:acme:error:unauthorized detail: Account is deactivated"
    )


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, "<html>nope</html>", "The remote server rejected the request (HTTP 400)."),
        (404, "", "The remote server could not find the requested item (HTTP 404)."),
        (503, "busy", "The remote server returned an error (HTTP 503)."),
        (418, '{"detail": "short and stout"}',
         "The remote server rejected the request (HTTP 418): short and stout"),
        (400, json.dumps({"api_key": [f"{XC_PASS} expired"]}),
         "The remote server rejected the request (HTTP 400): api_key: The remote server rejected this value."),
    ],
)
def test_an_error_from_another_upstream_is_not_called_dispatcharr(status, body, expected):
    detail = upstream_error_detail(_foreign_status_error(status, body))

    assert detail == expected
    assert "Dispatcharr" not in detail
    _assert_clean(detail)


def test_an_unknown_hand_built_prefix_is_not_called_dispatcharr():
    assert upstream_error_detail(Exception('Widget sync failed: 400 - {"detail": "x"}')) == (
        "The remote server rejected the request (HTTP 400): x"
    )


def test_a_name_ecm_did_not_choose_is_never_relayed():
    """The request tag is read against a fixed list: foreign text cannot become the label."""
    error = _foreign_status_error(400, "")
    error.request.extensions[UPSTREAM_NAME_EXTENSION] = f"Evil {PROVIDER_URL}"

    detail = upstream_error_detail(error)

    assert detail == "The remote server rejected the request (HTTP 400)."
    _assert_clean(detail)


def test_stored_exception_text_names_the_real_upstream():
    """The task-history / journal path inherits the mapping."""
    text = stored_exception_text(_foreign_status_error(401, "<html/>"))

    assert text == "The remote server refused the request (HTTP 401)."


def test_an_error_without_a_status_is_still_none():
    assert upstream_error_detail(RuntimeError(f"boom {PROVIDER_URL}")) is None


# ---------------------------------------------------------------------------
# Drift guard: every hand-built "<prefix> failed: <status> - <body>" raise in
# the backend has its upstream registered, so none falls back to the neutral
# name (or, before this bead, to "Dispatcharr") by accident.
# ---------------------------------------------------------------------------

_BACKEND = Path(__file__).resolve().parents[2]
_HAND_BUILT_RAISE_RE = re.compile(
    r"""raise\s+\w+\(\s*f["']([A-Za-z][A-Za-z ]*?) failed: \{[^}]*status_code\} - """
)


def test_every_hand_built_upstream_failure_names_its_upstream():
    from dispatcharr_client import _FAILURE_PREFIX_UPSTREAMS

    found = {}
    for path in _BACKEND.rglob("*.py"):
        if "tests" in path.relative_to(_BACKEND).parts:
            continue
        for match in _HAND_BUILT_RAISE_RE.finditer(path.read_text(encoding="utf-8")):
            found.setdefault(match.group(1), path.name)

    # The instrument: it sees the known raisers in both modules.
    assert {"Channel creation", "ACME request"} <= set(found)
    unregistered = {prefix: name for prefix, name in found.items() if prefix not in _FAILURE_PREFIX_UPSTREAMS}
    assert unregistered == {}
