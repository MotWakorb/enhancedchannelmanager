"""Upstream Dispatcharr 4xx bodies never reach API clients raw (enhancedchannelmanager-0tdde).

``upstream_http_exception`` maps a Dispatcharr 4xx to an ECM 4xx. Its detail
used to be the upstream body itself, so anything Dispatcharr echoed (request
fields, credential-bearing provider URLs, tokens) went straight to the API
client. These tests pin the safe mapping: DRF-style field errors keep their
field name and a scrubbed, bounded message; everything else is a fixed
message per status.

Synthetic sentinels only. Most tests rely on no registration: their redactions
come from a structural rule (URL omission, credential key=value masking), not
from a literal value sweep. Three tests register unique sentinels with the
process-lifetime scrubber, because the literal sweep is what they check: the
two split-secret tests at the early scan cut and the rejected-warning log test.
Those sentinels appear nowhere else, so registering them cannot change another
test's result.
"""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import dispatcharr_client
from dispatcharr_client import UPSTREAM_NAME_EXTENSION, upstream_http_exception

DISPATCHARR_TAG = {UPSTREAM_NAME_EXTENSION: dispatcharr_client.DISPATCHARR_UPSTREAM_NAME}

XC_USER = "synthetic-xc-user-0tdde-7f3a"
XC_PASS = "synthetic-xc-pass-0tdde-91c2"
TOKEN = "synthetic-token-0tdde-c4e8b1d2"
HOST = "synthetic-provider.invalid"
XC_URL = f"http://{HOST}:8080/get.php?username={XC_USER}&password={XC_PASS}&type=m3u_plus"


def _status_error(status: int, body: str, method: str = "PATCH") -> httpx.HTTPStatusError:
    # Tagged as the Dispatcharr client tags every request it sends (rd8k1).
    request = httpx.Request(method, "http://disp.invalid/api/thing/1/", extensions=DISPATCHARR_TAG)
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"{status} Client Error", request=request, response=response)


def _detail(status: int, body) -> str:
    text = body if isinstance(body, str) else json.dumps(body)
    mapped = upstream_http_exception(_status_error(status, text))
    assert mapped is not None
    return mapped.detail


def _assert_no_credentials(detail: str) -> None:
    for secret in (XC_USER, XC_PASS, TOKEN, HOST):
        assert secret not in detail


class TestSafeDetailMapping:
    def test_echoed_credential_url_never_reaches_detail(self):
        detail = _detail(400, {"server_url": [f"Could not fetch {XC_URL}: connection refused"]})

        _assert_no_credentials(detail)
        assert "username=" not in detail
        assert detail.startswith("server_url: ")
        assert "[URL omitted]" in detail

    def test_scheme_less_xc_query_credentials_are_masked(self):
        detail = _detail(
            400, {"url": [f"Bad source {HOST}/xmltv.php?username={XC_USER}&password={XC_PASS}"]}
        )

        # A bare host is not a credential and survives; the query values do not.
        assert XC_USER not in detail
        assert XC_PASS not in detail
        assert detail == (
            f"url: Bad source {HOST}/xmltv.php?username=***REDACTED***&password=***REDACTED***"
        )

    def test_token_value_in_free_text_is_redacted(self):
        detail = _detail(400, {"detail": f"Provider answered token={TOKEN} as expired"})

        assert TOKEN not in detail
        assert "***REDACTED***" in detail
        assert "as expired" in detail

    def test_bearer_token_is_redacted(self):
        detail = _detail(403, {"detail": f"Rejected Authorization Bearer {TOKEN}"})

        assert TOKEN not in detail

    def test_drf_field_errors_surface_as_field_to_message_mapping(self):
        detail = _detail(
            400,
            {
                "name": ["This field is required."],
                "channel_number": ["A valid number is required.", "Must be positive."],
            },
        )

        assert detail == (
            "name: This field is required. "
            "channel_number: A valid number is required.; Must be positive."
        )

    def test_single_detail_key_is_unwrapped(self):
        assert _detail(404, {"detail": "Not found."}) == "Not found."

    def test_html_body_becomes_generic_message(self):
        detail = _detail(
            400, f"<html><body><h1>Bad Request</h1><a href='{XC_URL}'>retry</a></body></html>"
        )

        assert detail == "Dispatcharr rejected the request (HTTP 400)."

    def test_plain_text_body_becomes_generic_message(self):
        assert _detail(404, f"No such source at {XC_URL}") == (
            "Dispatcharr could not find the requested item (HTTP 404)."
        )

    def test_empty_body_becomes_generic_message(self):
        assert _detail(409, "") == "Dispatcharr reported a conflict (HTTP 409)."

    def test_very_long_message_is_capped(self):
        detail = _detail(400, {"name": ["word " * 4000]})

        assert detail.startswith("name: word word")
        assert len(detail) <= 500
        assert detail.endswith("...")

    def test_single_token_longer_than_the_scan_window_is_dropped(self):
        # Cut mid-token, the token cannot be scrubbed reliably, so none of it is kept.
        assert _detail(400, {"name": ["x" * 20000]}) == (
            "Dispatcharr rejected the request (HTTP 400)."
        )

    def test_many_fields_are_capped(self):
        body = {f"field_{index}": [f"bad value {index} " * 20] for index in range(200)}

        detail = _detail(400, body)

        assert len(detail) <= 500
        assert "field_0: bad value 0" in detail
        assert "field_199" not in detail

    def test_nested_field_errors_use_dotted_paths(self):
        detail = _detail(400, {"streams": {"0": ["Invalid pk \"9\" - object does not exist."]}})

        assert detail == 'streams.0: Invalid pk "9" - object does not exist.'

    def test_list_of_serializer_errors_is_indexed(self):
        detail = _detail(400, [{"name": ["This field is required."]}, {}])

        assert detail == "0.name: This field is required."

    def test_top_level_list_of_strings_is_joined(self):
        assert _detail(400, ["First problem.", "Second problem."]) == (
            "First problem.; Second problem."
        )

    def test_non_string_leaves_are_dropped(self):
        detail = _detail(400, {"name": ["Too long."], "meta": {"count": 3, "ok": False}, "raw": None})

        assert detail == "name: Too long."

    def test_only_non_string_leaves_becomes_generic(self):
        assert _detail(400, {"count": 3, "items": [1, 2, {"x": None}]}) == (
            "Dispatcharr rejected the request (HTTP 400)."
        )

    def test_structures_deeper_than_the_limit_are_not_rendered(self):
        body = {"a": {"b": {"c": {"d": {"e": ["deep secret-ish text"]}}}}}

        assert _detail(400, body) == "Dispatcharr rejected the request (HTTP 400)."

    def test_unsafe_field_names_are_dropped(self):
        detail = _detail(400, {XC_URL: ["echoed as a key"], "name": ["Too long."]})

        _assert_no_credentials(detail)
        assert detail == "name: Too long."

    def test_credential_field_message_is_withheld_unless_canonical(self):
        detail = _detail(
            400,
            {
                "password": [f"'{XC_PASS}' is too common."],
                "username": ["This field may not be blank."],
            },
        )

        assert XC_PASS not in detail
        assert detail == (
            "password: Dispatcharr rejected this value. "
            "username: This field may not be blank."
        )

    def test_bare_exception_body_from_create_helpers_is_mapped_safely(self):
        exc = Exception(
            "Channel creation failed: 400 - "
            + json.dumps({"logo_url": [f"Cannot download {XC_URL}"]})
        )

        mapped = upstream_http_exception(exc)

        assert mapped is not None and mapped.status_code == 400
        _assert_no_credentials(mapped.detail)
        assert mapped.detail.startswith("logo_url: ")

    def test_server_errors_still_fall_through(self):
        assert upstream_http_exception(_status_error(503, json.dumps({"detail": "busy"}))) is None

    def test_upstream_error_detail_covers_5xx_without_raw_body(self):
        detail = dispatcharr_client.upstream_error_detail(_status_error(502, f"<html>{XC_URL}</html>"))

        assert detail == "Dispatcharr returned an error (HTTP 502)."

    def test_upstream_error_detail_is_none_for_non_upstream_errors(self):
        assert dispatcharr_client.upstream_error_detail(RuntimeError(f"boom {XC_URL}")) is None


VALUE = "S3CRET-0tdde-quoted-6d1e"


class TestReviewGaps:
    """Security review of 58557f41: quoted, nested and split-secret gaps."""

    @pytest.mark.parametrize(
        "fragment",
        [
            f'password="{VALUE}"',
            f"password='{VALUE}'",
            f'token="{VALUE}"',
            f"token='{VALUE}'",
            f'key="{VALUE}"',
            f"key='{VALUE}'",
            f"key={VALUE}",
            f'username="{VALUE}"',
            f'password = "{VALUE}"',
        ],
    )
    def test_quoted_credential_values_are_masked(self, fragment):
        detail = _detail(400, {"detail": f"Provider rejected {fragment} for this account"})

        assert VALUE not in detail
        assert "for this account" in detail

    @pytest.mark.parametrize(
        "body",
        [
            {"password": [[f"value {VALUE}"]]},
            {"password": {"0": [f"value {VALUE}"]}},
            {"credentials": {"password": [f"value {VALUE}"]}},
        ],
    )
    def test_any_credential_segment_withholds_the_message(self, body):
        detail = _detail(400, body)

        assert VALUE not in detail
        assert detail.endswith(": Dispatcharr rejected this value.")

    @pytest.mark.parametrize(
        "field",
        ["x-api-key", "X_API_KEY", "m3u_password", "xc_password", "client-secret",
         "refreshToken", "stream_key", "apikey", "api-key", "PASSWD"],
    )
    def test_credential_like_field_names_withhold_the_message(self, field):
        detail = _detail(400, {field: [f"'{VALUE}' is invalid"]})

        assert VALUE not in detail
        assert detail == f"{field}: Dispatcharr rejected this value."

    def test_credential_like_field_keeps_canonical_drf_wording(self):
        assert _detail(400, {"m3u_password": ["This field is required."]}) == (
            "m3u_password: This field is required."
        )

    def test_ordinary_field_names_are_not_treated_as_credentials(self):
        assert _detail(400, {"keyword": ["Too long."], "monkey": ["Bad."]}) == (
            "keyword: Too long. monkey: Bad."
        )

    def test_registered_secret_straddling_the_scan_window_leaves_no_prefix(self):
        from log_utils import register_sensitive_values

        secret = "ProviderPwSplit0tddeXyZ1234"  # 27 characters
        register_sensitive_values(secret)
        prefix = f"http://{HOST}/" + "a" * (790 - len(HOST) - 8)
        message = f"{prefix} {secret} trailing words here"
        assert len(prefix) < 800 < len(prefix) + 1 + len(secret)

        detail = _detail(400, {"detail": message})

        assert secret[:6] not in detail
        assert detail == "[URL omitted]"

    @pytest.mark.parametrize(
        "secret", ["Hunter2-Long/SecretTail9", "alpha beta gamma delta"]
    )
    def test_registered_secret_with_boundaries_leaves_no_prefix_at_any_cut(self, secret):
        from log_utils import register_sensitive_values

        register_sensitive_values(secret)
        url = f"http://{HOST}/"
        for inside in range(1, len(secret)):
            # The 800-character cut falls ``inside`` characters into the secret.
            filler = url + "a" * (800 - inside - 1 - len(url))
            message = f"{filler} {secret} trailing words here"
            assert message[:800].endswith(" " + secret[:inside])

            detail = _detail(400, {"detail": message})

            for length in range(4, len(secret) + 1):
                assert secret[:length] not in detail, (inside, detail)

    def test_deeply_nested_json_becomes_generic(self):
        body = "[" * 200000 + "]" * 200000

        assert _detail(400, body) == "Dispatcharr rejected the request (HTTP 400)."

    def test_walk_has_a_total_node_budget(self):
        import time

        inner = "{" + ",".join(f'"c{i}":1' for i in range(100)) + "}"
        middle = "{" + ",".join(f'"b{i}":{inner}' for i in range(100)) + "}"
        body = "{" + ",".join(f'"a{i}":{middle}' for i in range(100)) + "}"
        real = dispatcharr_client._safe_field_name
        calls = []

        def counting(name):
            calls.append(name)
            return real(name)

        start = time.perf_counter()
        with patch.object(dispatcharr_client, "_safe_field_name", side_effect=counting):
            detail = _detail(400, body)
        elapsed = time.perf_counter() - start

        assert detail == "Dispatcharr rejected the request (HTTP 400)."
        assert len(calls) <= 500
        assert elapsed < 5

    @pytest.mark.parametrize(
        "path",
        [
            f"{HOST}:8080/live/{XC_USER}/{XC_PASS}/1.ts",
            f"//{HOST}/live/{XC_USER}/{XC_PASS}/1.ts",
            f"{HOST}/movie/{XC_USER}/{XC_PASS}/77.mkv",
            f"//{HOST}:80/series/{XC_USER}/{XC_PASS}/9.mp4",
            f"{XC_USER}:{XC_PASS}@{HOST}:8080/get.php",
            f"//{XC_USER}:{XC_PASS}@{HOST}/xmltv.php",
        ],
    )
    def test_scheme_less_xc_paths_and_userinfo_are_omitted(self, path):
        detail = _detail(400, {"stream_url": [f"Cannot open {path} now"]})

        assert XC_USER not in detail
        assert XC_PASS not in detail
        assert detail == "stream_url: Cannot open [URL omitted] now"


LOG_SECRET = "synthetic-log-secret-0tdde-5b7c"


def _log_error() -> Exception:
    return Exception(
        f"Request failed: 400 - Rejected {LOG_SECRET} at {XC_URL}"
    )


def _groups_client():
    from tests.routers.test_channel_groups import _DEFAULT_GROUP, _channel_page

    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {}
    client.get_channels.return_value = _channel_page([])
    client.get_channel_groups.return_value = [_DEFAULT_GROUP]
    client.delete_channel_group.side_effect = _log_error()
    return client


def _channels_get_client():
    client = AsyncMock()
    client.get_channel.side_effect = _log_error()
    return client


def _channels_merge_streams_client():
    client = AsyncMock()
    client.get_channel.return_value = {"id": 1, "name": "Old", "streams": []}
    client.update_channel.side_effect = _log_error()
    return client


def _profiles_client():
    client = AsyncMock()
    client.get_channel_profiles.side_effect = _log_error()
    return client


def _epg_create_client():
    client = AsyncMock()
    client.create_epg_source.side_effect = _log_error()
    return client


def _epg_delete_client():
    client = AsyncMock()
    client.delete_epg_source.side_effect = _log_error()
    return client


class TestRejectedWarningsAreScrubbed:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("module", "factory", "method", "url", "body"),
        [
            ("channel_groups", _groups_client, "delete", "/api/channel-groups/1", None),
            ("channels", _channels_get_client, "get", "/api/channels/1", None),
            ("channels", _channels_merge_streams_client, "post", "/api/channels/1/add-stream", {"stream_id": 5}),
            ("profiles", _profiles_client, "get", "/api/channel-profiles", None),
            ("epg", _epg_create_client, "post", "/api/epg/sources", {"name": "X", "source_type": "xmltv"}),
            ("epg", _epg_delete_client, "delete", "/api/epg/sources/1", None),
        ],
    )
    async def test_rejected_warning_omits_secret_and_credentials(
        self, async_client, caplog, module, factory, method, url, body
    ):
        from log_utils import register_sensitive_values

        register_sensitive_values(LOG_SECRET)
        client = factory()
        kwargs = {"json": body} if body is not None else {}

        with patch(f"routers.{module}.get_client", return_value=client), \
             patch(f"routers.{module}.journal", create=True), \
             caplog.at_level("WARNING", logger=f"routers.{module}"):
            response = await getattr(async_client, method)(url, **kwargs)

        assert response.status_code == 400
        # Every warning the router emitted, not only the "rejected by
        # Dispatcharr" line: the group delete logs its failure from inside.
        messages = [
            r.getMessage() for r in caplog.records
            if r.name == f"routers.{module}" and r.levelname == "WARNING"
        ]
        assert any("Request failed: 400" in m for m in messages)
        for message in messages:
            for secret in (LOG_SECRET, XC_USER, XC_PASS):
                assert secret not in message


class TestRoutesNeverEchoRawBodies:
    @pytest.mark.asyncio
    async def test_patch_channel_rejection_detail_is_safe(self, async_client):
        body = json.dumps(
            {
                "logo_url": [f"Could not fetch {XC_URL}"],
                "name": ["Ensure this field has no more than 255 characters."],
                "custom_properties": {"auth": f"token={TOKEN}"},
            }
        )
        mock_client = AsyncMock()
        mock_client.get_channel.return_value = {"id": 1, "name": "Old"}
        mock_client.update_channel.side_effect = _status_error(400, body)

        with patch("routers.channels.get_client", return_value=mock_client), \
             patch("routers.channels.journal"):
            response = await async_client.patch("/api/channels/1", json={"name": "New"})

        assert response.status_code == 400
        detail = response.json()["detail"]
        _assert_no_credentials(detail)
        assert "name: Ensure this field has no more than 255 characters." in detail
        assert "logo_url: Could not fetch [URL omitted]" in detail

    @pytest.mark.asyncio
    async def test_patch_channel_html_rejection_is_generic(self, async_client):
        mock_client = AsyncMock()
        mock_client.get_channel.return_value = {"id": 1, "name": "Old"}
        mock_client.update_channel.side_effect = _status_error(
            400, f"<html><pre>{XC_URL}</pre></html>"
        )

        with patch("routers.channels.get_client", return_value=mock_client), \
             patch("routers.channels.journal"):
            response = await async_client.patch("/api/channels/1", json={"name": "New"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Dispatcharr rejected the request (HTTP 400)."

    @pytest.mark.asyncio
    async def test_create_channel_rejection_detail_is_safe(self, async_client):
        mock_client = AsyncMock()
        mock_client.create_channel.side_effect = Exception(
            "Channel creation failed: 400 - "
            + json.dumps({"stream_url": [f"{XC_URL} is unreachable"]})
        )

        with patch("routers.channels.get_client", return_value=mock_client), \
             patch("routers.channels.journal"):
            response = await async_client.post("/api/channels", json={"name": "ESPN"})

        assert response.status_code == 400
        detail = response.json()["detail"]
        _assert_no_credentials(detail)
        assert detail == "stream_url: [URL omitted] is unreachable"

    @pytest.mark.asyncio
    async def test_patch_m3u_account_rejection_never_echoes_xc_credentials(self, async_client):
        mock_client = AsyncMock()
        mock_client.get_m3u_account.return_value = {"id": 1, "name": "Provider"}
        mock_client.patch_m3u_account.side_effect = _status_error(
            400,
            json.dumps(
                {
                    "server_url": [f"Enter a valid URL. Got {XC_URL}"],
                    "password": [XC_PASS],
                }
            ),
        )

        with patch("routers.m3u.get_client", return_value=mock_client), \
             patch("routers.m3u.journal"):
            response = await async_client.patch(
                "/api/m3u/accounts/1", json={"server_url": "http://ok.invalid/"}
            )

        assert response.status_code == 400
        detail = response.json()["detail"]
        _assert_no_credentials(detail)
        assert detail == (
            "server_url: Enter a valid URL. Got [URL omitted] "
            "password: Dispatcharr rejected this value."
        )

    @pytest.mark.asyncio
    async def test_epg_grid_upstream_error_does_not_quote_the_request(self, async_client):
        request = httpx.Request(
            "GET", f"http://{HOST}/api/epg/grid/?token={TOKEN}", extensions=DISPATCHARR_TAG,
        )
        upstream = httpx.Response(400, request=request, text=f"<html>{XC_URL}</html>")
        mock_client = AsyncMock()
        mock_client.get_epg_grid.side_effect = httpx.HTTPStatusError(
            f"Client error '400 Bad Request' for url '{request.url}'",
            request=request,
            response=upstream,
        )

        with patch("routers.epg.get_client", return_value=mock_client):
            response = await async_client.get("/api/epg/grid")

        assert response.status_code == 400
        detail = response.json()["detail"]
        _assert_no_credentials(detail)
        assert detail == "Dispatcharr rejected the request (HTTP 400)."


    @pytest.mark.asyncio
    async def test_delete_channel_rejection_detail_and_log_are_scrubbed(self, async_client, caplog):
        request = httpx.Request("DELETE", f"http://disp.invalid/api/channels/channels/1/?token={TOKEN}")
        upstream = httpx.Response(
            400, request=request, text=json.dumps({"detail": f"Refused {XC_URL}"})
        )
        mock_client = AsyncMock()
        mock_client.get_channel.return_value = {"id": 1, "name": "Old"}
        mock_client.delete_channel.side_effect = httpx.HTTPStatusError(
            f"Client error '400 Bad Request' for url '{request.url}'",
            request=request,
            response=upstream,
        )

        with patch("routers.channels.get_client", return_value=mock_client), \
             patch("routers.channels.journal"), \
             caplog.at_level("WARNING", logger="routers.channels"):
            response = await async_client.delete("/api/channels/1")

        assert response.status_code == 400
        assert response.json()["detail"] == "Refused [URL omitted]"
        rejected = [r.getMessage() for r in caplog.records if "rejected by Dispatcharr" in r.getMessage()]
        assert len(rejected) == 1
        assert TOKEN not in rejected[0]


class TestBackupRestoreWarnings:
    @pytest.mark.asyncio
    async def test_channel_group_restore_warning_omits_raw_body(self):
        from routers import backup

        mock_client = AsyncMock()
        mock_client.get_channel_groups.return_value = []
        mock_client.create_channel_group.side_effect = Exception(
            "Channel group creation failed: 400 - "
            + json.dumps({"name": [f"Conflicts with {XC_URL}"]})
        )

        with patch("routers.backup.get_client", return_value=mock_client):
            result = await backup._restore_channel_groups([{"name": "News"}])

        assert len(result["warnings"]) == 1
        warning = result["warnings"][0]
        _assert_no_credentials(warning)
        assert warning == (
            "Failed to create channel group News: "
            "Dispatcharr rejected the request (HTTP 400): name: Conflicts with [URL omitted]"
        )
