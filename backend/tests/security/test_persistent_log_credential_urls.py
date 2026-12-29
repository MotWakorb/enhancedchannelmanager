"""The persistent log file scrubs credential URL shapes for values nobody
registered (enhancedchannelmanager-hbdsf).

A line not scrubbed at its own log site reaches ``ecm.log`` through
``log_utils._redact_persistent_string`` alone, which ran ``redact_secrets``
plus the registered-value sweep. An unregistered credential survived in an
Xtream Codes path, in userinfo of any scheme, under a query key
``redact_secrets`` does not know, and behind an IPv6 host. The file path now
adds only the credential URL rules of ``obfuscate.py`` (userinfo, the Xtream
Codes path shape, credential query names), with no host replacement.
``redact_secrets`` is unchanged: cloud-upload messages call it directly and
the path rule would rewrite cloud object paths.

Synthetic values only; none is registered with the process scrubber.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

import log_utils
import obfuscate
import observability
from cloud_storage.upload_security import redact_secrets

# (label, text, credential values that must not survive, text that must).
CREDENTIAL_SAMPLES = [
    ("http userinfo", "fetch http://hbuser:hbpass1@prov.invalid:8080/x failed",
     ("hbuser", "hbpass1"), "prov.invalid:8080/x"),
    ("redis userinfo", "redis://hbuser:hbpass2@cache.invalid:6379/0 refused",
     ("hbuser", "hbpass2"), "cache.invalid:6379/0"),
    ("ftp userinfo", "ftp://hbuser:hbpass3@files.invalid/pub", ("hbuser", "hbpass3"), "files.invalid/pub"),
    ("rtmp userinfo", "rtmp://hbuser:hbpass4@live.invalid/app", ("hbuser", "hbpass4"), "live.invalid/app"),
    ("xc live", "http://prov.invalid/live/hbxcuser5/hbxcpass5/1.ts",
     ("hbxcuser5", "hbxcpass5"), "prov.invalid/live/"),
    ("xc movie", "http://prov.invalid/movie/hbxcuser6/hbxcpass6/9.mkv",
     ("hbxcuser6", "hbxcpass6"), "prov.invalid/movie/"),
    ("xc extensionless", "http://prov.invalid/hbxcuser7/hbxcpass7/123",
     ("hbxcuser7", "hbxcpass7"), "prov.invalid/"),
    ("xc timeshift", "http://prov.invalid/timeshift/hbxcuser8/hbxcpass8/60/2026-01-01:10-00/5.ts",
     ("hbxcuser8", "hbxcpass8"), "/60/2026-01-01:10-00/5.ts"),
    ("query username", "http://prov.invalid/get.php?username=hbqu9&type=m3u", ("hbqu9",), "type=m3u"),
    ("query user", "http://prov.invalid/get.php?user=hbqu10", ("hbqu10",), "prov.invalid/get.php"),
    ("query pass", "http://prov.invalid/get.php?pass=hbqp11", ("hbqp11",), "prov.invalid/get.php"),
    ("query pwd", "http://prov.invalid/get.php?pwd=hbqp12", ("hbqp12",), "prov.invalid/get.php"),
    ("query u", "http://prov.invalid/get.php?u=hbqu13&x=1", ("hbqu13",), "x=1"),
    ("query p", "http://prov.invalid/get.php?p=hbqp14&x=1", ("hbqp14",), "x=1"),
    ("ipv6 query", "http://[2001:db8::1]:8080/get.php?username=hbv6u15&password=hbv6p15",
     ("hbv6u15", "hbv6p15"), "[2001:db8::1]:8080"),
    ("ipv6 xc path", "http://[fe80::1%25eth0]/live/hbv6u16/hbv6p16/7.ts",
     ("hbv6u16", "hbv6p16"), "[fe80::1%25eth0]/live/"),
    ("ipv6 userinfo", "http://hbv6u17:hbv6p17@[2001:db8::2]/x", ("hbv6u17", "hbv6p17"), "[2001:db8::2]/x"),
]

PLAIN_URLS = [
    "GET http://dispatcharr.invalid:9191/api/channels/channels/?page=2&page_size=50 -> 200",
    "https://[2001:db8::1]/api/epg/sources/",
    "s3://ecm-bucket/ecm/backups/ecm-backup-2026-11-28_120000.zip",
    "https://ecm-bucket.s3.amazonaws.com/ecm/backups/ecm-backup-2026-11-28_120000.zip",
]


def _file_log_value(text: str) -> str:
    """What the persistent log writes for a record whose message is ``text``."""
    rendered = json.dumps({"msg": text})
    return json.loads(log_utils._safe_persistent_record(rendered, 1 << 20))["msg"]


@pytest.mark.parametrize(("label", "text", "secrets", "kept"), CREDENTIAL_SAMPLES,
                         ids=[s[0] for s in CREDENTIAL_SAMPLES])
def test_file_log_drops_an_unregistered_credential(label, text, secrets, kept):
    written = _file_log_value(text)

    assert written != text
    for secret in secrets:
        assert secret not in written
    assert kept in written  # no host replacement, the location stays readable


@pytest.mark.parametrize("text", PLAIN_URLS)
def test_file_log_keeps_a_url_without_credentials_byte_identical(text):
    assert _file_log_value(text) == text


@pytest.mark.parametrize(("label", "text", "secrets", "kept"), CREDENTIAL_SAMPLES,
                         ids=[s[0] for s in CREDENTIAL_SAMPLES])
def test_file_log_drops_whatever_the_bundle_obfuscation_drops(label, text, secrets, kept):
    """Differential against the debug-bundle obfuscation: every credential its
    rules remove, the file path removes too. The file path keeps the host,
    and also masks the short ``u=``/``p=`` query names, which the shared
    vocabulary leaves to the registered-value rule."""
    bundle = obfuscate.obfuscate_text(text)
    written = _file_log_value(text)
    dropped_by_bundle = {s for s in secrets if s not in bundle}
    dropped_by_file = {s for s in secrets if s not in written}
    assert dropped_by_bundle <= dropped_by_file
    assert dropped_by_file == set(secrets)


def test_file_log_runs_the_obfuscate_rules_not_a_copy(monkeypatch):
    """A hand-copied mirror drifts. Replacing the obfuscate rules changes the
    file output, so the file path calls them."""
    monkeypatch.setattr(obfuscate, "_redact_xc_path_shape", lambda path: "/xc-rule-ran")
    monkeypatch.setattr(
        obfuscate, "_redact_query_credentials",
        lambda query, secrets, identities, extra_keys=frozenset(), nested=None: "query-rule-ran",
    )

    written = _file_log_value("http://prov.invalid/a/b?c=d")

    assert written == "http://prov.invalid/xc-rule-ran?query-rule-ran"


def test_redact_secrets_leaves_cloud_object_paths_alone():
    """Cloud-upload messages call ``redact_secrets`` directly; the Xtream Codes
    path rule would rewrite ``<dir>/<dir>/<digits>.<ext>`` object paths."""
    message = "Uploaded to webdav://dav.invalid/ecm/2026/11/28.zip"
    assert redact_secrets(message) == message


def test_a_scrub_failure_still_fails_closed(monkeypatch):
    def broken(text, **_):
        raise RuntimeError("rule failed")

    monkeypatch.setattr(obfuscate, "redact_text_url_credentials", broken)
    assert log_utils._redact_persistent_string("http://u:p@h.invalid/") == "***REDACTED***"


def test_real_file_handler_writes_no_unregistered_credential(tmp_path):
    handler = log_utils.InterProcessRotatingJsonHandler(
        tmp_path / "logs" / "ecm.log", max_bytes=1 << 20, backup_count=2,
    )
    handler.setFormatter(observability.JsonFormatter())
    handler.addFilter(observability._TraceIdFilter())
    try:
        for _, text, _, _ in CREDENTIAL_SAMPLES:
            handler.handle(logging.LogRecord(
                "hbdsf.test", logging.WARNING, __file__, 0, "upstream: %s", (text,), None,
            ))
    finally:
        handler.close()

    persisted = (tmp_path / "logs" / "ecm.log").read_text()
    assert len(persisted.splitlines()) == len(CREDENTIAL_SAMPLES)
    for _, _, secrets, kept in CREDENTIAL_SAMPLES:
        for secret in secrets:
            assert secret not in persisted
    assert "prov.invalid" in persisted
