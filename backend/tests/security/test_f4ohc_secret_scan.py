"""The repository-wide secret scan, and proof that it fires (bead enhancedchannelmanager-f4ohc).

``scripts/secret_scan.py`` holds the rules; CI runs it on every change in the
required ``Backend Tests`` check (see the last step of that job in
``.github/workflows/test.yml``). This module runs its ECM layer over every
tracked file, and proves each rule on planted, made-up values.

Every planted value is assembled at run time from fragments, so this file
never contains a complete credential shape for the scan to find in itself.
None of them is, or was ever, a real credential.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "secret_scan.py"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("ecm_secret_scan", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


scan = _load_scanner()

# Made-up fragments. Joined, they form the shapes the rules look for.
FAKE_HOST = "tv.zz-fake-provider" + ".net"
FAKE_USER = "example-" + "user"
FAKE_PASSWORD = "fake-test-" + "password"
FAKE_DIGITS = "4821" + "3907"


def _rules(text: str, path: str = "sample.py") -> list[tuple[int, str]]:
    return [(finding.line, finding.rule) for finding in scan.scan_text(path, text)]


# ─── The tree itself ──────────────────────────────────────────────────────


# Marked for the docs-only lane: docs and the CHANGELOG are where pasted sample
# data is likeliest to come back, and a docs-only change runs only these.
@pytest.mark.docs_content
def test_no_tracked_file_matches_an_ecm_credential_rule():
    findings = scan.scan_ecm(REPO_ROOT)

    # Rule and path:line only; the scanner never carries the value.
    assert findings == [], "ECM secret-scan findings:\n" + "\n".join(map(str, findings))


def test_the_baseline_is_fully_reviewed_and_keeps_its_digest_exclusions():
    baseline = json.loads((REPO_ROOT / ".secrets.baseline").read_text(encoding="utf-8"))

    assert baseline["version"] == "1.5.0"
    unreviewed = [
        f"{name}:{entry['line_number']}"
        for name, entries in baseline["results"].items()
        for entry in entries
        if entry.get("is_secret") is not False
    ]
    assert unreviewed == [], f"baseline entries not marked is_secret: false: {unreviewed}"
    filters = {item["path"]: item for item in baseline["filters_used"]}
    secret_patterns = set(filters["detect_secrets.filters.regex.should_exclude_secret"]["pattern"])
    # Content digests only (SHA-1, SHA-256, SHA-512, APK Q1 checksums). A
    # 32-character hex run stays in scope: that is an API-key shape here.
    assert secret_patterns == {
        "^[0-9a-fA-F]{40}$",
        "^[0-9a-fA-F]{64}$",
        "^[0-9a-fA-F]{128}$",
        "^Q1[A-Za-z0-9+/]{27}=$",
    }
    file_patterns = filters["detect_secrets.filters.regex.should_exclude_file"]["pattern"]
    assert file_patterns == ["^docker/python-third-party/artifact-index/[^/]+\\.pypi\\.json$"]


def test_the_allowlist_stays_small_and_every_entry_is_real_and_explained():
    assert len(scan.ECM_ALLOWLIST) <= 10
    for (path, rule), (count, reason) in scan.ECM_ALLOWLIST.items():
        assert (REPO_ROOT / path).is_file(), path
        assert rule in {"xtream-url", "numeric-password", "webhook-token"}
        assert count >= 1
        assert len(reason) > 20


# ─── xtream-url ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "host",
    [
        "provider.invalid",
        "provider.example.invalid",
        "provider.example",
        "example.com",
        "tv.example.net",
        "iptv.example.org",
        "provider.test",
        "localhost",
        "dispatcharr",
        "127.0.0.1",
        "192.0.2.10",
        "198.51.100.7",
        "203.0.113.5",
        "[2001:db8::2]",
        "{HOST}",
    ],
)
def test_a_credential_url_on_a_reserved_host_does_not_fire(host):
    text = (
        f'a = "http://{FAKE_USER}:{FAKE_PASSWORD}@{host}/get.php"\n'
        f'b = "http://{host}:8080/get.php?username={FAKE_USER}&password={FAKE_PASSWORD}"\n'
        f'c = "http://{host}/live/{FAKE_USER}/{FAKE_PASSWORD}/1.ts"\n'
        f'd = "http://{host}:8080/{FAKE_USER}/{FAKE_PASSWORD}/1234"\n'
    )
    assert _rules(text) == []


@pytest.mark.parametrize(
    "url",
    [
        f"http://{FAKE_USER}:{FAKE_PASSWORD}@{FAKE_HOST}/get.php",
        f"rtmp://{FAKE_USER}:{FAKE_PASSWORD}@{FAKE_HOST}:1935/app",
        f"http://{FAKE_HOST}:8080/get.php?username={FAKE_USER}&password={FAKE_PASSWORD}&type=m3u_plus",
        f"HTTP://{FAKE_HOST.upper()}/player_api.php?username={FAKE_USER}&password={FAKE_PASSWORD}",
        f"{FAKE_HOST}/xmltv.php?username={FAKE_USER}&password={FAKE_PASSWORD}",
        f"http://{FAKE_HOST}/live/{FAKE_USER}/{FAKE_PASSWORD}/12345.ts",
        f"http://{FAKE_HOST}/movie/{FAKE_USER}/{FAKE_PASSWORD}/12345.mkv",
        f"http://{FAKE_HOST}/series/{FAKE_USER}/{FAKE_PASSWORD}/12345.mp4",
        f"http://{FAKE_HOST}:8080/{FAKE_USER}/{FAKE_PASSWORD}/12345",
        f"http://{FAKE_HOST}:8080/{FAKE_USER}/{FAKE_PASSWORD}/12345.m3u8",
        # A private address is not a documentation range: a real operator's
        # LAN credentials are still credentials.
        f"http://{FAKE_USER}:{FAKE_PASSWORD}@10.0.0" + ".5:9191/api/",
    ],
)
def test_a_credential_url_on_a_non_reserved_host_fires(url):
    assert _rules(f'url = "{url}"\n') == [(1, "xtream-url")]


def test_the_brief_example_fires_only_off_the_reserved_host():
    query = f"/get.php?username={FAKE_USER}&password={FAKE_PASSWORD}"
    reserved = f"http://{FAKE_USER}:{FAKE_PASSWORD}@provider.invalid{query}"
    real_looking = f"http://{FAKE_USER}:{FAKE_PASSWORD}@{FAKE_HOST}{query}"

    assert _rules(reserved) == []
    assert _rules(real_looking) == [(1, "xtream-url")]


@pytest.mark.parametrize(
    "text",
    [
        # Bare placeholder pairs against a real vendor host, as the
        # outbound-policy tests write them.
        "https://" + "user:pw" + "@graph.microsoft.com/v1.0/me",
        "https://" + "u:p" + "@api.dropboxapi.com/2/x",
        "http://" + FAKE_HOST + ":8080/get.php?username=" + "a&password=" + "b",
        # Templated values.
        "http://{user}:{password}@" + FAKE_HOST + "/x",
        "http://%s:%s@" + FAKE_HOST + "/live/%s/%s/1.ts",
        "http://${USER}:${PASS}@" + FAKE_HOST + "/x",
        "http://<user>:<pass>@" + FAKE_HOST + "/x",
        # An ordinary REST path with a port is not the short Xtream form.
        "http://" + FAKE_HOST + ":9191/api/channels/1234567890/",
        "https://" + FAKE_HOST + ":8443/api/webhooks/1/x",
        "http://" + FAKE_HOST + ":9191/a/b/123/more",
    ],
)
def test_placeholders_and_ordinary_paths_do_not_fire(text):
    assert _rules(f'x = "{text}"\n') == []


def test_a_plausible_value_next_to_a_placeholder_word_still_fires():
    # Only a pair made entirely of placeholder words is skipped.
    text = "https://" + FAKE_USER + ":pw@" + FAKE_HOST + "/x"
    assert _rules(text) == [(1, "xtream-url")]


# ─── numeric-password ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        '"password": "' + FAKE_DIGITS + '"',
        "'xc_password': '" + FAKE_DIGITS + "'",
        "smtp-pass = " + FAKE_DIGITS,
        "PASSWORD=" + FAKE_DIGITS,
        "password: " + FAKE_DIGITS,
        "pwd => '" + FAKE_DIGITS + "'",
        '"password": ' + FAKE_DIGITS + ",",
        # Whatever the host: the leaked password must not come back inside a
        # URL that happens to use a reserved host.
        "http://provider.invalid/get.php?username=" + FAKE_USER + "&password=" + FAKE_DIGITS,
    ],
)
def test_a_password_keyed_digit_run_fires(line):
    assert ("numeric-password" in {rule for _, rule in _rules(line)}), line


@pytest.mark.parametrize(
    "line",
    [
        '"password": "' + "1234" + "5678" + '"',
        '"password": "' + "8765" + "4321" + '"',
        '"password": "' + "0000" + "0000" + '"',
        '"password": "' + "1212" + "1212" + '"',
        '"password": "' + "123" + "456" + '"',
        '"password": "' + "48213" + '"',
        '"bypass": ' + FAKE_DIGITS,
        '"passenger_id": ' + FAKE_DIGITS,
        '"password_min_length": ' + FAKE_DIGITS,
        '"password": "' + FAKE_DIGITS + 'x"',
    ],
)
def test_fake_short_or_non_password_digit_runs_do_not_fire(line):
    assert "numeric-password" not in {rule for _, rule in _rules(line)}, line


# ─── webhook-token ────────────────────────────────────────────────────────

DISCORD_HOOK = "https://discord.com/api/" + "webhooks/" + "1" * 18 + "/" + "Qm7vT2kR9xLp" * 6
DISCORD_BOT = "M" + "Tk4NzY1NDMyMTA5ODc2NTQz" + ".G" + "abcde" + "." + "Zx8Wv7Ut6Sr5Qp4On3Ml2Kj1Ih0Gf"
TELEGRAM_BOT = "4821" + "39071:" + "AA" + "Gq7Lm2Xr9Tz4pWk8Hn3Vd6Bs1Cy5Fj0Rt"
SLACK_HOOK = "https://hooks.slack.com/" + "services/" + "T0ZQ9X2LM/B0ZQ9X2LN/" + "Qm7vT2kR9xLpWb4N"
SLACK_TOKEN = "xox" + "b-" + "4821390712-Qm7vT2kR9xLpWb4N"


@pytest.mark.parametrize("token", [DISCORD_HOOK, DISCORD_BOT, TELEGRAM_BOT, SLACK_HOOK, SLACK_TOKEN])
def test_a_webhook_or_bot_token_shape_fires(token):
    assert _rules(f'token = "{token}"\n') == [(1, "webhook-token")]


@pytest.mark.parametrize(
    "token",
    [
        "https://discord.com/api/" + "webhooks/" + "1" * 18 + "/" + "fake-test-token" * 3,
        "4821" + "39071:" + "AA" + "SyntheticTokenForRedactionTests0",
        "xox" + "b-" + "example-not-a-token-value",
        # Telegram's own documented example token.
        "123456789:" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ],
)
def test_a_token_marked_fake_or_the_documented_example_does_not_fire(token):
    assert _rules(f'token = "{token}"\n') == []


# ─── Reporting and the allowlist ──────────────────────────────────────────


def test_findings_name_the_line_and_the_output_never_carries_the_value(tmp_path, capsys):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "clean.md").write_text("Use `http://provider.invalid/get.php`.\n")
    (tmp_path / "docs" / "leaky.md").write_text(
        "intro\n\n"
        f"    http://{FAKE_HOST}/get.php?username={FAKE_USER}&password={FAKE_DIGITS}\n"
        f"    password: {FAKE_DIGITS}\n"
    )

    status = scan.main(["--layer", "ecm", "--root", str(tmp_path)])
    out, err = capsys.readouterr()

    assert status == 1
    assert scan.scan_ecm(tmp_path) == [
        scan.Finding("docs/leaky.md", 3, "numeric-password"),
        scan.Finding("docs/leaky.md", 3, "xtream-url"),
        scan.Finding("docs/leaky.md", 4, "numeric-password"),
    ]
    assert "docs/leaky.md:3" in out
    for value in (FAKE_DIGITS, FAKE_USER, FAKE_HOST):
        assert value not in out + err


def test_an_allowlist_entry_covers_only_its_count(monkeypatch):
    path = "backend/tests/sample_fixture.py"
    line = f'u = "http://{FAKE_USER}:{FAKE_PASSWORD}@{FAKE_HOST}/x"\n'
    monkeypatch.setitem(scan.ECM_ALLOWLIST, (path, "xtream-url"), (1, "planted for this test"))

    assert scan.scan_text(path, line) == []
    # A second match in the same file exceeds the reviewed count: both report.
    assert [f.line for f in scan.scan_text(path, line * 2)] == [1, 2]
    # The entry is per path: the same text elsewhere fires.
    assert scan.scan_text("backend/other.py", line) != []


def test_the_walk_fallback_scans_an_exported_tree(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text('p = {"password": "' + FAKE_DIGITS + '"}\n')
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "y.js").write_text('p = {"password": "' + FAKE_DIGITS + '"}\n')
    (tmp_path / "binary.bin").write_bytes(b"\0" + FAKE_DIGITS.encode())

    assert scan.scan_ecm(tmp_path) == [scan.Finding("backend/x.py", 1, "numeric-password")]


# ─── detect-secrets layer ─────────────────────────────────────────────────


def _baseline_with(results: dict) -> dict:
    baseline = json.loads((REPO_ROOT / ".secrets.baseline").read_text(encoding="utf-8"))
    baseline["results"] = results
    return baseline


def test_the_detect_secrets_layer_reports_new_findings_and_unreviewed_entries(tmp_path, capsys):
    pytest.importorskip("detect_secrets")
    # An AWS-access-key shape, made up and assembled here.
    key = "AKIA" + "ZQ9X2LMN7VB4" + "KJ3H"
    (tmp_path / "config.py").write_text(f'aws_key = "{key}"\n')
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(_baseline_with({})))

    new, unreviewed = scan.scan_detect_secrets(tmp_path, baseline_path, processes=1)
    assert [(f.path, f.line) for f in new] == [("config.py", 1)]
    assert unreviewed == []

    status = scan.main(
        ["--layer", "detect-secrets", "--root", str(tmp_path), "--baseline", str(baseline_path)]
    )
    out, err = capsys.readouterr()
    assert status == 1
    assert "config.py:1" in out
    assert key not in out + err

    # Recorded in the baseline but not marked reviewed: still a failure.
    from detect_secrets.core import baseline as ds_baseline
    from detect_secrets.core.secrets_collection import SecretsCollection

    collected = SecretsCollection()
    import os

    previous = os.getcwd()
    os.chdir(tmp_path)
    try:
        collected.scan_file("config.py")
    finally:
        os.chdir(previous)
    results = ds_baseline.format_for_output(collected)["results"]
    baseline_path.write_text(json.dumps(_baseline_with(results)))
    new, unreviewed = scan.scan_detect_secrets(tmp_path, baseline_path, processes=1)
    assert new == []
    assert [(f.path, f.line) for f in unreviewed] == [("config.py", 1)] * len(unreviewed)
    assert unreviewed

    # Reviewed as a false positive: passes, at any line.
    for entries in results.values():
        for entry in entries:
            entry["is_secret"] = False
    baseline_path.write_text(json.dumps(_baseline_with(results)))
    (tmp_path / "config.py").write_text(f'# moved down\n\naws_key = "{key}"\n')
    assert scan.scan_detect_secrets(tmp_path, baseline_path, processes=1) == ([], [])
