"""Dispatcharr 401/403/429 at the shared upstream policy (enhancedchannelmanager-s2ti6).

``upstream_http_exception`` used to turn every upstream 4xx except 404 into a
400, so a Dispatcharr rate limit (429) and a rejection of ECM's own Dispatcharr
credentials (401/403) reached the caller as if the operator's input were wrong.
These tests pin the distinct mapping:

* 429 -> 503 with a retry hint, carrying a validated, clamped ``Retry-After``
  when Dispatcharr sent a usable one;
* 401/403 -> 502 with a fixed operator-readable detail that points at the
  Dispatcharr connection settings and never relays the upstream body;
* everything else unchanged (other 4xx -> 400, 404 -> 404, 5xx -> None).

By the time a 401 or 429 reaches this helper the client has already spent its
own token refresh and bounded 429 backoff (``DispatcharrClient._request``), so
the helper only decides what the caller is told.
"""
from datetime import UTC, datetime
from email.utils import format_datetime
from unittest.mock import patch

import dispatcharr_client
import httpx
import pytest
from dispatcharr_client import (
    UPSTREAM_AUTH_REJECTED_DETAIL,
    UPSTREAM_FORBIDDEN_DETAIL,
    UPSTREAM_RATE_LIMITED_DETAIL,
    UPSTREAM_RETRY_AFTER_MAX_SECONDS,
    upstream_http_exception,
)

SECRET = "synthetic-s2ti6-token-5d1e9a"
_FIXED_NOW = 1_800_000_000.0


def _status_error(status: int, body: str = "", headers: dict | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://disp.invalid/api/thing/")
    response = httpx.Response(status, request=request, text=body, headers=headers or {})
    return httpx.HTTPStatusError(f"{status} Client Error", request=request, response=response)


class TestRateLimit:
    def test_429_maps_to_503_with_retry_hint(self):
        mapped = upstream_http_exception(_status_error(429, '{"detail": "Request was throttled."}'))

        assert mapped is not None
        assert mapped.status_code == 503
        assert mapped.detail == UPSTREAM_RATE_LIMITED_DETAIL
        assert mapped.detail == "Dispatcharr is rate-limiting requests; try again shortly."

    def test_integer_retry_after_is_passed_through(self):
        mapped = upstream_http_exception(_status_error(429, headers={"Retry-After": "17"}))

        assert mapped.headers == {"Retry-After": "17"}

    def test_fractional_retry_after_rounds_up(self):
        mapped = upstream_http_exception(_status_error(429, headers={"Retry-After": "2.2"}))

        assert mapped.headers == {"Retry-After": "3"}

    def test_http_date_retry_after_becomes_seconds(self):
        when = datetime.fromtimestamp(_FIXED_NOW + 42, tz=UTC)
        with patch.object(dispatcharr_client, "_now", lambda: _FIXED_NOW):
            mapped = upstream_http_exception(
                _status_error(429, headers={"Retry-After": format_datetime(when, usegmt=True)})
            )

        assert mapped.headers == {"Retry-After": "42"}

    def test_huge_retry_after_is_clamped(self):
        mapped = upstream_http_exception(_status_error(429, headers={"Retry-After": "86400"}))

        assert mapped.headers == {"Retry-After": str(UPSTREAM_RETRY_AFTER_MAX_SECONDS)}
        assert UPSTREAM_RETRY_AFTER_MAX_SECONDS == 300

    @pytest.mark.parametrize("value", ["soon", "-5", "inf", "nan", "", "1e400", f"x{SECRET}"])
    def test_unusable_retry_after_is_dropped(self, value):
        mapped = upstream_http_exception(_status_error(429, headers={"Retry-After": value}))

        assert mapped.status_code == 503
        assert not mapped.headers

    def test_missing_retry_after_sends_no_header(self):
        mapped = upstream_http_exception(_status_error(429))

        assert not mapped.headers

    def test_string_shaped_429_maps_to_503_without_header(self):
        # Hand-built client errors carry no response headers.
        mapped = upstream_http_exception(Exception('Channel creation failed: 429 - {"detail": "throttled"}'))

        assert mapped.status_code == 503
        assert mapped.detail == UPSTREAM_RATE_LIMITED_DETAIL
        assert not mapped.headers

    def test_client_rate_limited_error_maps_to_503(self):
        # The exact shape the client raises once its 429 budget is spent.
        request = httpx.Request("POST", "http://disp.invalid/api/accounts/token/")
        response = httpx.Response(429, request=request, headers={"Retry-After": "60"})
        exc = dispatcharr_client._rate_limited_error(response, "Retry-After exceeds the 30s wait budget")

        mapped = upstream_http_exception(exc)

        assert mapped.status_code == 503
        assert mapped.headers == {"Retry-After": "60"}


class TestCredentialRejection:
    @pytest.mark.parametrize("body", [
        f'{{"detail": "Given token not valid for any token type", "token": "{SECRET}"}}',
        f"<html>Unauthorized Bearer {SECRET}</html>",
        "",
    ])
    def test_401_maps_to_502_with_fixed_detail(self, body):
        mapped = upstream_http_exception(_status_error(401, body))

        assert mapped.status_code == 502
        assert mapped.detail == UPSTREAM_AUTH_REJECTED_DETAIL
        assert mapped.detail == (
            "Dispatcharr rejected ECM's login. Check the Dispatcharr connection settings."
        )
        assert SECRET not in mapped.detail
        assert not mapped.headers

    def test_403_maps_to_502_with_fixed_detail(self):
        mapped = upstream_http_exception(
            _status_error(403, f'{{"detail": "Invalid API key {SECRET}"}}')
        )

        assert mapped.status_code == 502
        assert mapped.detail == UPSTREAM_FORBIDDEN_DETAIL
        assert "Dispatcharr connection settings" in mapped.detail
        assert SECRET not in mapped.detail

    @pytest.mark.parametrize("status", [401, 403])
    def test_string_shaped_credential_rejection_maps_to_502(self, status):
        mapped = upstream_http_exception(
            Exception(f'Logo upload failed: {status} - {{"detail": "bad api key {SECRET}"}}')
        )

        assert mapped.status_code == 502
        assert SECRET not in mapped.detail

    def test_login_failure_maps_to_502(self):
        # ``_login`` re-raises the token endpoint's HTTPStatusError on bad credentials.
        request = httpx.Request("POST", "http://disp.invalid/api/accounts/token/")
        response = httpx.Response(
            401, request=request,
            text='{"detail": "No active account found with the given credentials"}',
        )
        mapped = upstream_http_exception(
            httpx.HTTPStatusError("401 Unauthorized", request=request, response=response)
        )

        assert mapped.status_code == 502
        assert mapped.detail == UPSTREAM_AUTH_REJECTED_DETAIL


class TestUnchanged:
    @pytest.mark.parametrize("status", [400, 405, 409, 410, 413, 422])
    def test_other_4xx_still_400_with_safe_detail(self, status):
        mapped = upstream_http_exception(_status_error(status, '{"name": ["This field may not be blank."]}'))

        assert mapped.status_code == 400
        assert mapped.detail == "name: This field may not be blank."
        assert not mapped.headers

    def test_404_still_404(self):
        mapped = upstream_http_exception(_status_error(404, '{"detail": "Not found."}'))

        assert mapped.status_code == 404
        assert mapped.detail == "Not found."

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_5xx_still_falls_through(self, status):
        assert upstream_http_exception(_status_error(status, "oops")) is None

    def test_network_error_still_falls_through(self):
        assert upstream_http_exception(httpx.ConnectError("refused")) is None
