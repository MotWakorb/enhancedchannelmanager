"""The generic JSON webhook alert method (GH #1026 part 2, bead 8hatb).

Contracts under test, by seam:

* **Validation** (``WebhookMethod.validate_config``): only http(s); no
  userinfo or fragment; the shared SSRF chokepoint (``security.ssrf``) refuses
  private, loopback-in-public-only, link-local / cloud-metadata addresses and a
  DNS name that resolves to one; headers are bounded, CRLF-free, never a
  framing header, and require https; the mask placeholder is never accepted
  as a value.
* **Payload contract** (``build_payload``): exactly the ``ecm.alert.v1`` keys
  the published JSON schema (``docs/schemas/ecm.alert.v1.json``) requires,
  ``metadata`` redacted, ``source`` / ``entity_id`` derived from the real
  producers' metadata (``derive_subject``), digest events nested.
* **Delivery** (``WebhookMethod.send``): goes through the pinned SSRF
  transport (connects to the validated IP, keeps the hostname as ``Host``),
  re-validates DNS at send time (rebinding), never follows a redirect, caps
  the response read, and records failures as fixed, secret-free text.

DNS is pinned with ``tests.conftest.patch_ssrf_dns`` and the network is an
``httpx.MockTransport`` placed UNDER the real ``SSRFPinnedTransport``, so the
SSRF layer under test is the production one.
"""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx
import pytest

import alert_methods
from alert_methods import AlertMessage, create_method
import alert_methods_webhook
from alert_methods_webhook import (
    MAX_RESPONSE_BYTES,
    SCHEMA_ID,
    WebhookMethod,
    build_payload,
    derive_subject,
)
from security import ssrf
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from tests.conftest import patch_ssrf_dns

PUBLIC_IP = "93.184.216.34"
URL = "https://hooks.example.com/api/webhook/<synthetic-hook-id>"
BEARER = "Bearer <synthetic-webhook-bearer>"
SCHEMA_PATH = Path(__file__).resolve().parents[3] / "docs" / "schemas" / "ecm.alert.v1.json"


def _valid(config, mode=SSRFMode.LAN_FRIENDLY, ips=(PUBLIC_IP,)):
    with patch_ssrf_dns(*ips), patch.object(ssrf, "get_ssrf_mode", return_value=mode):
        return WebhookMethod.validate_config(config)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
class TestValidation:
    def test_accepts_https_url_with_bearer_header_and_timeout(self):
        assert _valid({
            "webhook_url": URL,
            "headers": {"Authorization": BEARER, "X-Source": "ecm"},
            "timeout_seconds": 5,
        }) == (True, "")

    def test_accepts_plain_http_lan_receiver_without_headers(self):
        # Home Assistant on the LAN: http, private address, no headers. The
        # shared SSRF policy allows RFC1918 in LAN-friendly mode.
        assert _valid(
            {"webhook_url": "http://homeassistant.local:8123/api/webhook/<id>"},
            ips=("192.168.1.20",),
        ) == (True, "")

    @pytest.mark.parametrize("url", [
        None, 42, "", "hooks.example.com/x", "/relative", "ftp://hooks.example.com/x",
        "file:///etc/passwd", "gopher://hooks.example.com/", "https://",
        "https://user:pass@hooks.example.com/x", "https://hooks.example.com/x#frag",
        "https://hooks.example.com/has space", "https://hooks.example.com:bad/x",
        "https://hooks.example.com/" + "a" * 2100,
    ])
    def test_rejects_malformed_or_non_http_urls(self, url):
        valid, error = _valid({"webhook_url": url})
        assert valid is False
        assert error

    @pytest.mark.parametrize("ip", [
        "169.254.169.254",          # cloud metadata (IMDS)
        "169.254.10.1",             # link-local
        "0.0.0.0",
        "224.0.0.1",                # multicast
        "fd00:ec2::254",            # AWS IMDS inside IPv6 ULA (ULA itself is LAN, m1s9w)
        "::ffff:169.254.169.254",   # IPv4-mapped IMDS
    ])
    def test_rejects_always_denied_literal_ips_in_lan_mode(self, ip):
        host = f"[{ip}]" if ":" in ip else ip
        valid, error = _valid({"webhook_url": f"https://{host}/hook"})
        assert valid is False
        assert "outbound address policy" in error

    @pytest.mark.parametrize("ip", ["10.0.0.5", "192.168.1.1", "172.16.0.9", "127.0.0.1"])
    def test_rejects_private_and_loopback_in_public_only_mode(self, ip):
        valid, error = _valid({"webhook_url": f"https://{ip}/hook"}, mode=SSRFMode.PUBLIC_ONLY)
        assert valid is False
        assert "outbound address policy" in error

    def test_rejects_dns_name_resolving_to_metadata_address(self):
        valid, error = _valid({"webhook_url": URL}, ips=("169.254.169.254",))
        assert valid is False
        assert "outbound address policy" in error

    def test_rejects_dns_name_with_any_private_record_in_public_only_mode(self):
        # One public and one private record: the chokepoint rejects the whole
        # name (cherry-picking the public one is the rebinding bypass).
        valid, _ = _valid({"webhook_url": URL}, mode=SSRFMode.PUBLIC_ONLY, ips=(PUBLIC_IP, "10.1.2.3"))
        assert valid is False

    def test_rejects_unresolvable_host_fail_closed(self):
        def _boom(host, port):
            raise OSError("no such host")

        with patch.object(ssrf, "_resolve", _boom), \
                patch.object(ssrf, "get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY):
            valid, error = WebhookMethod.validate_config({"webhook_url": URL})
        assert valid is False
        assert "resolve" in error

    @pytest.mark.parametrize("value", ["********", "***REDACTED***"])
    def test_rejects_mask_placeholders_as_url(self, value):
        valid, _ = _valid({"webhook_url": value})
        assert valid is False

    @pytest.mark.parametrize("headers, fragment", [
        ("not-a-dict", "headers"),
        ({"Bad Name": "x"}, "header name"),
        ({"X-Ok": "line\r\nInjected: 1"}, "header value"),
        ({"X-Ok": "nul\x00"}, "header value"),
        ({"X-Ok": ""}, "header value"),
        ({"X-Ok": 5}, "header value"),
        ({"X-Ok": "v" * 1025}, "header value"),
        ({"Host": "evil.example"}, "cannot be set"),
        ({"content-length": "1"}, "cannot be set"),
        ({"Content-Type": "text/plain"}, "cannot be set"),
        ({"Transfer-Encoding": "chunked"}, "cannot be set"),
        ({"X-A": "1", "x-a": "2"}, "more than once"),
        ({f"X-H{i}": "v" for i in range(11)}, "at most"),
        ({"Authorization": "********"}, "masked"),
        ({"Authorization": "***REDACTED***"}, "masked"),
    ])
    def test_rejects_bad_headers(self, headers, fragment):
        valid, error = _valid({"webhook_url": URL, "headers": headers})
        assert valid is False
        assert fragment in error

    def test_headers_require_https(self):
        valid, error = _valid(
            {"webhook_url": "http://hooks.example.com/x", "headers": {"Authorization": BEARER}},
        )
        assert valid is False
        assert "https" in error

    @pytest.mark.parametrize("timeout", [0, 31, -1, 2.5, True, "10", None])
    def test_rejects_out_of_range_timeout(self, timeout):
        valid, error = _valid({"webhook_url": URL, "timeout_seconds": timeout})
        assert valid is False
        assert "timeout_seconds" in error

    def test_rejects_unknown_config_keys(self):
        valid, error = _valid({"webhook_url": URL, "method": "PUT"})
        assert valid is False
        assert "method" in error


# ---------------------------------------------------------------------------
# Payload contract
# ---------------------------------------------------------------------------
class TestPayloadContract:
    def _message(self, **overrides):
        values = dict(
            title="EPG refresh failed",
            message="Source Guide A returned 502",
            notification_type="error",
            source="EPG Refresh",
            metadata={"source_id": 4, "duration_seconds": 1.5},
            alert_category="epg_refresh",
        )
        values.update(overrides)
        return AlertMessage(**values)

    def test_exact_v1_shape(self):
        # Policy decision of 2026-12-02 (option b): the reporter's field names from
        # #1026 (schema_version, timestamp, category, source, entity_id,
        # metadata), keeping event_id and ecm_version as extras. This replaced
        # the earlier schema / sent_at / source(=category) / details names.
        timestamp = datetime(2026, 12, 1, 12, 30, 0)
        payload = build_payload(
            self._message(metadata={"source_id": 4, "source_name": "Guide A", "duration_seconds": 1.5}),
            event_id="2b0f4f0e-7a3c-4d43-9a8b-3b9a1e0c2d11",
            timestamp=timestamp,
            version="0.18.2-0137",
        )
        assert payload == {
            "schema_version": "ecm.alert.v1",
            "event_id": "2b0f4f0e-7a3c-4d43-9a8b-3b9a1e0c2d11",
            "timestamp": "2026-12-01T12:30:00Z",
            "severity": "error",
            "category": "epg_refresh",
            "source": "Guide A",
            "entity_id": "4",
            "title": "EPG refresh failed",
            "message": "Source Guide A returned 502",
            "metadata": {"source_id": 4, "source_name": "Guide A", "duration_seconds": 1.5},
            "ecm_version": "0.18.2-0137",
        }
        assert SCHEMA_ID == "ecm.alert.v1"

    def test_exact_key_set(self):
        assert set(build_payload(self._message())) == {
            "schema_version", "event_id", "timestamp", "severity", "category", "source",
            "entity_id", "title", "message", "metadata", "ecm_version",
        }

    def test_defaults_fill_event_id_time_and_version(self):
        payload = build_payload(self._message())
        uuid.UUID(payload["event_id"])
        assert payload["timestamp"].endswith("Z")
        datetime.fromisoformat(payload["timestamp"][:-1])
        assert isinstance(payload["ecm_version"], str) and payload["ecm_version"]
        json.dumps(payload, allow_nan=False)

    def test_uncategorised_alert_is_other_and_unknown_severity_is_info(self):
        payload = build_payload(self._message(alert_category=None, notification_type="weird"))
        assert payload["category"] == "other"
        assert payload["severity"] == "info"

    def test_metadata_is_redacted_and_json_safe(self):
        payload = build_payload(self._message(metadata={
            "password": "<synthetic-password>",
            "nested": {"api_key": "<synthetic-key>", "ok": [1, "two"]},
            "playlist": "http://provider.example/get.php?username=u1&password=<synthetic-pass>",
            "when": datetime(2026, 1, 2),
            "ratio": float("nan"),
        }))
        metadata = payload["metadata"]
        assert metadata["password"] == "***REDACTED***"
        assert metadata["nested"]["api_key"] == "***REDACTED***"
        assert metadata["nested"]["ok"] == [1, "two"]
        assert "<synthetic-pass>" not in metadata["playlist"]
        playlist_urls = re.findall(r'https?://[^\s")]+', metadata["playlist"])
        assert len(playlist_urls) == 1, metadata["playlist"]
        assert urlsplit(playlist_urls[0]).hostname == "provider.example", metadata["playlist"]
        assert metadata["when"] == "2026-01-02 00:00:00"
        assert metadata["ratio"] is None
        json.dumps(payload, allow_nan=False)

    def test_payload_matches_published_schema(self):
        schema = json.loads(SCHEMA_PATH.read_text())
        assert schema["properties"]["schema_version"]["const"] == SCHEMA_ID
        # Additive evolution: consumers must ignore fields they do not know.
        assert schema.get("additionalProperties", True) is True
        for message in (
            self._message(metadata={"source_id": 4, "source_name": "Guide A"}),   # source/entity_id set
            self._message(alert_category="probe_failures", metadata={"failed_count": 2}),  # both null
        ):
            payload = build_payload(message)
            assert set(schema["required"]) == set(payload)
            assert set(schema["properties"]) == set(payload)
            _check_against_schema(payload, schema)

    def test_schema_types_source_and_entity_id_as_nullable_strings(self):
        schema = json.loads(SCHEMA_PATH.read_text())
        for key in ("source", "entity_id"):
            assert sorted(schema["properties"][key]["type"]) == ["null", "string"], key


GUIDE_PATH = SCHEMA_PATH.parents[1] / "user_guide" / "notifications" / "generic-webhook.md"


@pytest.mark.docs_content
def test_guide_example_payloads_match_the_schema():
    """Every JSON example in the operator guide uses the current field names."""
    import re

    schema = json.loads(SCHEMA_PATH.read_text())
    blocks = re.findall(r"```json\n(.*?)\n```", GUIDE_PATH.read_text(), re.S)
    examples = [json.loads(block) for block in blocks]
    examples = [example for example in examples if "schema_version" in example]
    # The M3U refresh alert, the digest and the M3U change digest (0m06f.7.2).
    assert len(examples) == 3
    for example in examples:
        assert set(example) == set(schema["required"])
        _check_against_schema(example, schema)
        for event in example["metadata"].get("events", []):
            assert set(event) == {
                "severity", "category", "source", "entity_id", "title", "message", "metadata",
            }


# The backend venv has no jsonschema, so this checks the subset of JSON Schema
# the ecm.alert.v1 document uses: type (single or list), const and enum.
_JSON_TYPES = {"string": str, "object": dict, "null": type(None)}


def _check_against_schema(payload, schema):
    for key, spec in schema["properties"].items():
        types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        assert isinstance(payload[key], tuple(_JSON_TYPES[t] for t in types)), key
        if "const" in spec:
            assert payload[key] == spec["const"], key
        if "enum" in spec:
            assert payload[key] in spec["enum"], key


# ---------------------------------------------------------------------------
# source / entity_id derivation (policy decision of 2026-12-02)
# ---------------------------------------------------------------------------
# Each case is the metadata a real producer sends (grepped at the call site).
_SUBJECT_CASES = [
    # routers/epg.py: refresh success / timeout carry the id and the name.
    ("epg_refresh", {"source_id": 4, "source_name": "Guide A", "duration": 2.0}, ("Guide A", "4")),
    # routers/epg.py: trigger failure carries only the id.
    ("epg_refresh", {"source_id": 4, "error": "x"}, (None, "4")),
    # routers/m3u.py: refresh success / timeout / error.
    ("m3u_refresh", {"account_id": 7, "account_name": "Provider B", "timeout": True}, ("Provider B", "7")),
    # routers/m3u.py: trigger failure.
    ("m3u_refresh", {"account_id": 7, "error": "refresh trigger failed"}, (None, "7")),
    # task_engine._notify_task_result: one scheduled task, any task category.
    ("task_results", {"task_id": "cleanup", "task_name": "Cleanup", "duration_seconds": 3}, ("Cleanup", "cleanup")),
    ("probe_failures", {"task_id": "stream_probe", "task_name": "Stream Probe", "streams_failed": 2},
     ("Stream Probe", "stream_probe")),
    ("channel_pipeline", {"task_id": "auto_creation", "task_name": "Channel Pipeline"},
     ("Channel Pipeline", "auto_creation")),
    ("dbas_backup", {"task_id": "dbas_backup", "task_name": "DBAS Backup"}, ("DBAS Backup", "dbas_backup")),
    # stream_prober.py manual probe: covers many streams, no single item.
    ("probe_failures", {"total": 10, "failed_count": 2, "failure_breakdown": {}}, (None, None)),
    # task_scheduler progress / journal residue / pipeline skips: no item keys.
    ("task_results", {"progress": {"current": 0}}, (None, None)),
    ("channel_pipeline", {}, (None, None)),
    # profile_conflict_review: a review row, not a named item (a trade-off).
    ("profile_conflicts", {"review_id": 3, "fingerprint": "abc"}, (None, None)),
    # version_check / the notifications API: nothing to name.
    ("other", {"latest_version": "1.0", "current_version": "0.9"}, (None, None)),
    ("other", None, (None, None)),
    # Category-specific keys only count in their own category: an account id
    # in an EPG alert is not that alert's subject.
    ("epg_refresh", {"account_id": 7, "account_name": "Provider B"}, (None, None)),
    ("task_results", {"source_id": 4, "source_name": "Guide A"}, (None, None)),
    # Never invent: wrong types and empty values are null.
    ("epg_refresh", {"source_id": True, "source_name": ""}, (None, None)),
    ("epg_refresh", {"source_id": 4.5, "source_name": 12}, (None, None)),
    ("m3u_refresh", {"account_id": "", "account_name": "   "}, (None, None)),
    ("m3u_refresh", {"account_id": "9", "account_name": "Provider C"}, ("Provider C", "9")),
]


@pytest.mark.parametrize("category, metadata, expected", _SUBJECT_CASES)
def test_derive_subject(category, metadata, expected):
    assert derive_subject(category, metadata) == expected


@pytest.mark.parametrize("category, metadata, expected", _SUBJECT_CASES)
def test_payload_carries_derived_subject_and_keeps_metadata(category, metadata, expected):
    payload = build_payload(AlertMessage("t", "m", metadata=metadata, alert_category=category))
    assert (payload["source"], payload["entity_id"]) == expected
    # The values stay in metadata too.
    assert payload["metadata"] == (metadata or {})


def test_credential_bearing_source_name_is_scrubbed():
    # Synthetic values without angle brackets: those are not valid userinfo
    # characters, so a URL holding them is not parsed as a URL at all.
    name = "Guide (http://alice:synthSrcPass1@epg.example.com/xmltv.php?username=alice&password=synthQuery1)"
    source, entity_id = derive_subject("epg_refresh", {"source_id": 4, "source_name": name})
    assert entity_id == "4"
    assert "synthSrcPass1" not in source
    assert "synthQuery1" not in source
    assert source.startswith("Guide (http://")
    # Parse the URL out of the source and compare its host instead of a
    # substring test.
    urls = re.findall(r'https?://[^\s")]+', source)
    assert len(urls) == 1, source
    parsed = urlsplit(urls[0])
    assert parsed.hostname == "epg.example.com", source
    assert parsed.password != "synthSrcPass1", source
    # The copy in metadata gets the same scrubbing.
    payload = build_payload(AlertMessage("t", "m", metadata={"source_id": 4, "source_name": name},
                                         alert_category="epg_refresh"))
    assert payload["source"] == source
    assert payload["metadata"]["source_name"] == source


def test_xtream_path_pair_in_account_name_is_scrubbed():
    name = "http://provider.example:8080/live/synthXcUser1/synthXcPass1/1.ts"
    source, entity_id = derive_subject("m3u_refresh", {"account_id": 2, "account_name": name})
    assert entity_id == "2"
    assert "synthXcPass1" not in source
    assert "synthXcUser1" not in source
    urls = re.findall(r'https?://[^\s")]+', source)
    assert len(urls) == 1, source
    assert urlsplit(urls[0]).hostname == "provider.example", source


def test_registered_secret_inside_a_source_name_is_scrubbed():
    # A name containing a value ECM registered as a secret (for example a
    # webhook header token) is swept like any stored text. tests/conftest.py
    # isolates the process-lifetime registry per test.
    import log_utils

    token = "synthRegisteredToken0123456789"
    log_utils.register_sensitive_values(token)
    source, _ = derive_subject("m3u_refresh", {"account_id": 2, "account_name": f"Acct {token}"})
    assert token not in source
    assert source.startswith("Acct ")


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
class _Recorder:
    def __init__(self, responder=None):
        self.requests = []
        self._responder = responder or (lambda request: httpx.Response(204))

    def __call__(self, request):
        self.requests.append(request)
        return self._responder(request)


@pytest.fixture
def network(monkeypatch):
    """Real SSRFPinnedTransport over a recording MockTransport."""
    holder = {"recorder": _Recorder(), "mode": SSRFMode.LAN_FRIENDLY}

    def _transport():
        return SSRFPinnedTransport(
            inner=httpx.MockTransport(holder["recorder"]), mode=holder["mode"],
        )

    monkeypatch.setattr(alert_methods_webhook, "_transport", _transport)
    # Other suites clear the process-global registry without restoring it.
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    return holder


def _method(**config):
    """Built the production way: create_method registers the secrets with the log scrubber."""
    values = {"webhook_url": URL, "headers": {"Authorization": BEARER}}
    values.update(config)
    method = create_method("webhook", 3, "Home Assistant", values)
    assert isinstance(method, WebhookMethod)
    return method


@pytest.mark.parametrize("name, value, registered", [
    ("Authorization", "Bearer x", True),
    ("Cookie", "s=12", True),
    ("X-Api-Key", "abcd", True),
    ("X-Auth-Token", "tkn1", True),
    ("X-Hub-Signature", "sha=1", True),
    ("X-Secret", "sec1", True),
    ("X-Password", "pas1", True),
    # Under the 4-character floor a name match alone registers nothing
    # (enhancedchannelmanager-f88y3.25 item 9: ``X-Monkey: 1``).
    ("Cookie", "s=1", False),
    ("X-Api-Key", "abc", False),
    ("X-Auth-Token", "t", False),
    ("Priority", "4", False),
    ("Tags", "warning", False),
    ("X-Source", "ecm", False),
    ("X-Opaque", "0123456789abcdef", True),     # 16 characters: treated as a secret
    ("X-Opaque", "0123456789abcde", False),     # 15 characters: not
])
def test_scrubber_harvests_only_credential_like_header_values(name, value, registered):
    """Security review W-1: the log scrubber gets a header value only when it
    looks like a credential (auth-style name, or at least 16 characters)."""
    from credential_sentinel import collect_credential_values

    secrets, identities = collect_credential_values(
        {"method_type": "webhook", "config": {"webhook_url": URL, "headers": {name: value}}},
    )
    assert (value in secrets) is registered
    assert value not in identities
    assert URL in secrets


def test_production_transport_is_the_ssrf_pinned_one():
    # The delivery tests below swap the INNER network for a recorder; this
    # pins that the transport production builds is the SSRF-pinned one.
    with patch.object(ssrf, "get_ssrf_mode", return_value=SSRFMode.PUBLIC_ONLY):
        transport = alert_methods_webhook._transport()
    assert isinstance(transport, SSRFPinnedTransport)
    assert transport._mode is SSRFMode.PUBLIC_ONLY


class TestDelivery:
    async def test_posts_contract_json_to_pinned_ip_with_headers(self, network):
        with patch_ssrf_dns(PUBLIC_IP):
            ok = await _method().send(AlertMessage(
                "Probe done", "3 failed", "warning", "Stream Probe",
                {"failed_count": 3}, alert_category="probe_failures",
            ))
        assert ok is True
        [request] = network["recorder"].requests
        assert request.method == "POST"
        assert request.url.host == PUBLIC_IP          # connected by validated IP
        assert request.headers["host"] == "hooks.example.com"
        assert request.extensions["sni_hostname"] == "hooks.example.com"
        assert request.headers["authorization"] == BEARER
        assert request.headers["content-type"] == "application/json"
        body = json.loads(request.content)
        assert body["schema_version"] == "ecm.alert.v1"
        assert body["severity"] == "warning"
        assert body["category"] == "probe_failures"
        assert (body["source"], body["entity_id"]) == (None, None)
        assert body["metadata"] == {"failed_count": 3}

    async def test_dns_rebinding_to_metadata_at_send_time_is_refused(self, network):
        # Saved while the name resolved publicly; now it answers IMDS.
        with patch_ssrf_dns("169.254.169.254"):
            method = _method()
            ok = await method.send(AlertMessage("t", "m"))
        assert ok is False
        assert network["recorder"].requests == []
        assert "outbound address policy" in method.last_error

    async def test_private_target_refused_at_send_time_in_public_only_mode(self, network):
        network["mode"] = SSRFMode.PUBLIC_ONLY
        with patch_ssrf_dns("10.0.0.7"):
            ok = await _method().send(AlertMessage("t", "m"))
        assert ok is False
        assert network["recorder"].requests == []

    async def test_redirect_is_not_followed(self, network):
        network["recorder"] = _Recorder(lambda request: httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        ))
        with patch_ssrf_dns(PUBLIC_IP):
            method = _method()
            ok = await method.send(AlertMessage("t", "m"))
        assert ok is False
        assert len(network["recorder"].requests) == 1
        assert "redirect" in method.last_error

    async def test_response_body_read_is_capped(self, network):
        consumed = {"bytes": 0}

        class _Endless(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(1024):
                    consumed["bytes"] += 1024
                    yield b"x" * 1024

        network["recorder"] = _Recorder(lambda request: httpx.Response(200, stream=_Endless()))
        with patch_ssrf_dns(PUBLIC_IP):
            ok = await _method().send(AlertMessage("t", "m"))
        assert ok is True
        assert consumed["bytes"] <= MAX_RESPONSE_BYTES + 1024

    async def test_non_2xx_fails_with_status_only(self, network):
        network["recorder"] = _Recorder(lambda request: httpx.Response(401, text=BEARER))
        with patch_ssrf_dns(PUBLIC_IP):
            method = _method()
            ok = await method.send(AlertMessage("t", "m"))
        assert ok is False
        assert method.last_error == "The webhook answered HTTP 401"

    async def test_transport_error_is_stored_as_fixed_text(self, network, caplog):
        def _fail(request):
            raise httpx.ConnectError(f"connect failed for {URL} with {BEARER}")

        network["recorder"] = _Recorder(_fail)
        with patch_ssrf_dns(PUBLIC_IP):
            method = _method()
            ok = await method.send(AlertMessage("t", "m"))
        assert ok is False
        assert method.last_error == "ConnectError (see the server log for details)"
        assert "<synthetic-hook-id>" not in caplog.text
        assert "<synthetic-webhook-bearer>" not in caplog.text

    async def test_invalid_stored_config_never_sends(self, network):
        with patch_ssrf_dns(PUBLIC_IP):
            ok = await _method(headers={"Host": "x"}).send(AlertMessage("t", "m"))
        assert ok is False
        assert network["recorder"].requests == []

    async def test_digest_is_one_event_with_nested_events(self, network):
        messages = [
            AlertMessage("A", "one", "error", "EPG Refresh", {"source_id": 1}, alert_category="epg_refresh"),
            AlertMessage("B", "two", "success", "M3U Refresh", None, alert_category="m3u_refresh"),
        ]
        with patch_ssrf_dns(PUBLIC_IP):
            ok = await _method().send_digest(messages)
        assert ok is True
        [request] = network["recorder"].requests
        body = json.loads(request.content)
        assert body["category"] == "digest"
        assert body["severity"] == "error"
        # The events are about different items, so the digest has no subject.
        assert (body["source"], body["entity_id"]) == (None, None)
        assert body["metadata"]["message_count"] == 2
        events = body["metadata"]["events"]
        assert [event["category"] for event in events] == ["epg_refresh", "m3u_refresh"]
        assert events[0] == {
            "severity": "error", "category": "epg_refresh", "source": None, "entity_id": "1",
            "title": "A", "message": "one", "metadata": {"source_id": 1},
        }
        assert (events[1]["source"], events[1]["entity_id"], events[1]["metadata"]) == (None, None, {})
        _check_against_schema(body, json.loads(SCHEMA_PATH.read_text()))

    async def test_digest_of_one_item_carries_its_subject(self, network):
        meta = {"account_id": 7, "account_name": "Provider B"}
        messages = [
            AlertMessage("M3U Refresh: Provider B", "timed out", "warning", "M3U Refresh", dict(meta),
                         alert_category="m3u_refresh"),
            AlertMessage("M3U Refresh: Provider B", "done", "success", "M3U Refresh", dict(meta, duration=4.0),
                         alert_category="m3u_refresh"),
        ]
        with patch_ssrf_dns(PUBLIC_IP):
            assert await _method().send_digest(messages) is True
        body = json.loads(network["recorder"].requests[0].content)
        assert (body["category"], body["source"], body["entity_id"]) == ("digest", "Provider B", "7")
        assert [(e["source"], e["entity_id"]) for e in body["metadata"]["events"]] == [("Provider B", "7")] * 2

    async def test_digest_subject_needs_the_same_category_too(self, network):
        # EPG source 3 and M3U account 3 share an id but are different items.
        messages = [
            AlertMessage("a", "a", metadata={"source_id": 3, "source_name": "Same"}, alert_category="epg_refresh"),
            AlertMessage("b", "b", metadata={"account_id": 3, "account_name": "Same"}, alert_category="m3u_refresh"),
        ]
        with patch_ssrf_dns(PUBLIC_IP):
            assert await _method().send_digest(messages) is True
        body = json.loads(network["recorder"].requests[0].content)
        assert (body["source"], body["entity_id"]) == (None, None)

    async def test_digest_subject_ignores_a_shared_null(self, network):
        messages = [AlertMessage("a", "a", alert_category="other"), AlertMessage("b", "b", alert_category="other")]
        with patch_ssrf_dns(PUBLIC_IP):
            assert await _method().send_digest(messages) is True
        body = json.loads(network["recorder"].requests[0].content)
        assert (body["source"], body["entity_id"]) == (None, None)

    async def test_test_connection_reports_stored_error(self, network):
        network["recorder"] = _Recorder(lambda request: httpx.Response(500))
        with patch_ssrf_dns(PUBLIC_IP):
            ok, message = await _method().test_connection()
        assert ok is False
        assert message == "Test failed: The webhook answered HTTP 500"
        body = json.loads(network["recorder"].requests[0].content)
        assert body["category"] == "test"
        assert (body["source"], body["entity_id"]) == (None, None)


class TestTotalDeadline:
    """Security review W-2: ``timeout_seconds`` bounds the WHOLE delivery.

    httpx timeouts are per phase, so a receiver that drips one byte every
    0.2 s never trips a 1 s read timeout. Deliveries run one after another
    under the manager's buffer lock, so one such receiver stalled every
    destination (reproduced at 35.7 s with timeout_seconds=1). This uses a
    real local socket and the production pinned transport (127.0.0.1 is
    allowed in LAN-friendly mode)."""

    async def test_drip_receiver_fails_within_the_deadline(self, monkeypatch):
        import asyncio
        import time

        drips = []

        async def _drip(reader, writer):
            async def _send():
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    response = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n" + b"x" * 100000
                    for byte in response:
                        writer.write(bytes([byte]))
                        await writer.drain()
                        await asyncio.sleep(0.2)
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    writer.close()

            drips.append(asyncio.ensure_future(_send()))

        server = await asyncio.start_server(_drip, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)
        monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
        method = create_method("webhook", 9, "drip", {
            "webhook_url": f"http://127.0.0.1:{port}/hook", "timeout_seconds": 1,
        })
        try:
            started = time.monotonic()
            ok = await asyncio.wait_for(method.send(AlertMessage("t", "m")), 5)
            elapsed = time.monotonic() - started
        finally:
            for task in drips:
                task.cancel()
            server.close()
            await server.wait_closed()

        assert ok is False
        assert elapsed < 1.5
        assert method.last_error == "The webhook did not finish within 1 seconds"
