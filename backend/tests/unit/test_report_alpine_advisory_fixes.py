"""Report-only watcher for Alpine fixes to tracked advisories (bead da8kc).

The fixtures under ``fixtures/alpine/advisory-watch/`` are trimmed from the
official responses captured 2026-12-13: secdb v3.24 main.json (full body
SHA256 3b4aada9...21cb) and the v3.24 main x86_64 APKINDEX (full archive SHA256
cd3ad6c6...9990), keeping every record for the seven tracked source packages
byte-for-byte. The "newly fixed" cases edit a copy of that real feed.

The ``-20261224`` pair is trimmed the same way from the responses captured
2026-12-24T12:11:38Z: secdb v3.24 main.json (full body SHA256
fa231074...c943, Last-Modified 2026-12-22T06:32:13Z) and the v3.24 main x86_64
APKINDEX (full archive SHA256 287932a1...4758). In it Alpine lists the GLib,
BusyBox and SQLite CLI fixes that beads 4izbc.3, yoq8i and 4izbc acknowledge.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "report_alpine_advisory_fixes.py"
FIXTURES = REPO_ROOT / "backend/tests/fixtures/alpine/advisory-watch"
SECDB_MAIN = FIXTURES / "secdb-v3.24-main-20261213.json"
APKINDEX_MAIN = FIXTURES / "APKINDEX-v3.24-main-x86_64-20261213.txt"
SECDB_MAIN_20261224 = FIXTURES / "secdb-v3.24-main-20261224.json"
APKINDEX_MAIN_20261224 = FIXTURES / "APKINDEX-v3.24-main-x86_64-20261224.txt"


def _load():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("report_alpine_advisory_fixes", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watch = _load()


def _apkindex_archive(text: str) -> bytes:
    """Wrap the recorded APKINDEX text the way Alpine serves it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body in (("DESCRIPTION", b"v3.24\n"), ("APKINDEX", text.encode())):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def _real_secdb() -> dict:
    return json.loads(SECDB_MAIN.read_text(encoding="utf-8"))


def _with_fix(secdb: dict, source: str, version: str, entries: list[str]) -> dict:
    mutated = copy.deepcopy(secdb)
    package = next(p["pkg"] for p in mutated["packages"] if p["pkg"]["name"] == source)
    package["secfixes"][version] = entries
    return mutated


def _fetcher(secdb: dict | bytes | Exception, index: bytes | Exception | None = None):
    """Serve the secdb and both architectures' APKINDEX from fixtures."""
    index = _apkindex_archive(APKINDEX_MAIN.read_text(encoding="utf-8")) if index is None else index
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if url == "https://secdb.alpinelinux.org/v3.24/main.json":
            payload = secdb
        elif url.startswith("https://dl-cdn.alpinelinux.org/alpine/v3.24/main/") and url.endswith(
            "/APKINDEX.tar.gz"
        ):
            payload = index
        else:
            raise AssertionError(f"unexpected URL {url}")
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, dict):
            return json.dumps(payload).encode()
        return payload

    fetch.calls = calls
    return fetch


def _tracked(**overrides) -> list:
    records = [
        {
            "source": "coreutils",
            "repository": "main",
            "advisories": ["CVE-2026-56391", "CVE-2026-56392"],
            "tracking": "enhancedchannelmanager-4izbc.2",
        },
        {
            "source": "glib",
            "repository": "main",
            "advisories": ["CVE-2026-58016"],
            "tracking": "enhancedchannelmanager-4izbc.3",
        },
        {
            "source": "sqlite",
            "repository": "main",
            "advisories": ["CVE-2026-119371"],
            "tracking": "enhancedchannelmanager-4izbc.1",
            "acknowledged_fixed_version": "3.54.1-r0",
        },
    ]
    document = {"schema_version": 1, "distroversion": "v3.24", "records": records}
    document.update(overrides)
    return watch.load_tracked(document)


def _by_advisory(report) -> dict:
    return {row["advisory"]: row for row in report["rows"]}


def test_recorded_real_feed_reports_the_current_known_state():
    report = watch.build_report(_tracked(), _fetcher(_real_secdb()))

    rows = _by_advisory(report)
    assert rows["CVE-2026-56391"]["status"] == "UNFIXED"
    assert rows["CVE-2026-56392"]["status"] == "UNFIXED"
    assert rows["CVE-2026-58016"]["status"] == "UNFIXED"
    assert rows["CVE-2026-119371"]["status"] == "ACKNOWLEDGED_FIXED"
    assert rows["CVE-2026-119371"]["fixed_versions"] == ["3.54.1-r0"]
    # Current versions come from the recorded APKINDEX, by origin.
    assert rows["CVE-2026-56391"]["current"] == {"x86_64": ["9.11-r0"], "aarch64": ["9.11-r0"]}
    assert rows["CVE-2026-119371"]["current"]["x86_64"] == ["3.54.1-r0"]
    assert report["warnings"] == []


def test_a_newly_fixed_tracked_advisory_is_reported_as_a_warning():
    secdb = _with_fix(_real_secdb(), "coreutils", "9.12-r0", ["CVE-2026-56391"])

    report = watch.build_report(_tracked(), _fetcher(secdb))

    rows = _by_advisory(report)
    assert rows["CVE-2026-56391"]["status"] == "NEWLY_FIXED"
    assert rows["CVE-2026-56391"]["fixed_versions"] == ["9.12-r0"]
    assert rows["CVE-2026-56392"]["status"] == "UNFIXED"
    newly = [w for w in report["warnings"] if "CVE-2026-56391" in w["message"]]
    assert len(newly) == 1
    assert "9.12-r0" in newly[0]["message"]
    assert "enhancedchannelmanager-4izbc.2" in newly[0]["message"]
    assert not any("CVE-2026-56392" in w["message"] for w in report["warnings"])


def test_a_composite_secdb_entry_counts_but_a_longer_id_does_not():
    secdb = _with_fix(_real_secdb(), "glib", "2.88.5-r0", ["CVE-2026-58016 GHSL-2026-001"])
    # A longer ID that starts with a tracked one, under the tracked package.
    secdb = _with_fix(secdb, "coreutils", "9.12-r0", ["CVE-2026-563910"])

    rows = _by_advisory(watch.build_report(_tracked(), _fetcher(secdb)))

    assert rows["CVE-2026-58016"]["status"] == "NEWLY_FIXED"
    assert rows["CVE-2026-56391"]["status"] == "UNFIXED"


def test_a_further_fix_after_the_acknowledged_one_is_new():
    secdb = _with_fix(_real_secdb(), "sqlite", "3.54.2-r0", ["CVE-2026-119371"])

    report = watch.build_report(_tracked(), _fetcher(secdb))

    row = _by_advisory(report)["CVE-2026-119371"]
    assert row["status"] == "NEWLY_FIXED"
    assert row["fixed_versions"] == ["3.54.1-r0", "3.54.2-r0"]


def test_an_acknowledged_fix_that_disappears_is_reported():
    secdb = _real_secdb()
    sqlite = next(p["pkg"] for p in secdb["packages"] if p["pkg"]["name"] == "sqlite")
    del sqlite["secfixes"]["3.54.1-r0"]

    report = watch.build_report(_tracked(), _fetcher(secdb))

    assert _by_advisory(report)["CVE-2026-119371"]["status"] == "ACKNOWLEDGED_FIX_ABSENT"
    assert any("CVE-2026-119371" in w["message"] for w in report["warnings"])


def test_a_version_zero_entry_is_a_not_affected_claim_not_a_fix():
    # Real secdb uses version "0" for records Alpine considers not affected.
    secdb = _with_fix(_real_secdb(), "glib", "0", ["CVE-2026-58016"])

    report = watch.build_report(_tracked(), _fetcher(secdb))

    row = _by_advisory(report)["CVE-2026-58016"]
    assert row["status"] == "NOT_AFFECTED_CLAIM"
    assert row["fixed_versions"] == []
    message = next(w["message"] for w in report["warnings"] if "CVE-2026-58016" in w["message"])
    assert "not a fix" in message


@pytest.mark.parametrize(
    "payload",
    [
        b"<html>maintenance</html>",
        json.dumps({"packages": []}).encode(),
        json.dumps({**_real_secdb(), "distroversion": "v3.23"}).encode(),
        json.dumps({**_real_secdb(), "packages": [{"pkg": {"name": "glib", "secfixes": []}}]}).encode(),
        b'{"a": 1, "a": 2}',
    ],
    ids=["not-json", "wrong-shape", "wrong-branch", "bad-secfixes", "duplicate-keys"],
)
def test_a_malformed_feed_is_a_warning_and_every_record_is_unknown(payload):
    report = watch.build_report(_tracked(), _fetcher(payload))

    assert {row["status"] for row in report["rows"]} == {"UNKNOWN"}
    assert any("malformed" in w["message"] for w in report["warnings"]), report["warnings"]


@pytest.mark.parametrize(
    "error",
    [
        URLError("Temporary failure in name resolution"),
        HTTPError("https://secdb.alpinelinux.org/v3.24/main.json", 503, "Service Unavailable", {}, None),
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
    ],
    ids=["dns", "http-503", "timeout", "reset"],
)
def test_a_network_error_is_a_warning_and_every_record_is_unknown(error):
    report = watch.build_report(_tracked(), _fetcher(error))

    assert {row["status"] for row in report["rows"]} == {"UNKNOWN"}
    assert any("could not fetch" in w["message"] for w in report["warnings"]), report["warnings"]


def test_an_unavailable_package_index_still_reports_fixes():
    secdb = _with_fix(_real_secdb(), "coreutils", "9.12-r0", ["CVE-2026-56391"])

    report = watch.build_report(_tracked(), _fetcher(secdb, URLError("down")))

    row = _by_advisory(report)["CVE-2026-56391"]
    assert row["status"] == "NEWLY_FIXED"
    assert row["current"] == {"x86_64": None, "aarch64": None}
    assert any("APKINDEX" in w["message"] for w in report["warnings"])


def test_a_corrupt_package_index_is_a_warning():
    report = watch.build_report(_tracked(), _fetcher(_real_secdb(), b"not a tarball"))

    assert _by_advisory(report)["CVE-2026-58016"]["status"] == "UNFIXED"
    assert any("APKINDEX" in w["message"] for w in report["warnings"])


def test_main_always_exits_zero_and_writes_the_summary(tmp_path, monkeypatch, capsys):
    tracked = tmp_path / "tracked.json"
    tracked.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "distroversion": "v3.24",
                "records": [
                    {
                        "source": "coreutils",
                        "repository": "main",
                        "advisories": ["CVE-2026-56391"],
                        "tracking": "enhancedchannelmanager-4izbc.2",
                    }
                ],
            }
        )
    )
    summary = tmp_path / "summary.md"
    secdb = _with_fix(_real_secdb(), "coreutils", "9.12-r0", ["CVE-2026-56391"])
    monkeypatch.setattr(watch, "fetch", _fetcher(secdb))

    assert watch.main(["--tracked", str(tracked), "--summary", str(summary)]) == 0

    out = capsys.readouterr().out
    assert "::warning title=Alpine fix available::" in out
    text = summary.read_text()
    assert "CVE-2026-56391" in text and "NEWLY_FIXED" in text and "9.12-r0" in text


def test_main_exits_zero_when_every_fetch_fails(tmp_path, monkeypatch, capsys):
    def offline(url):
        raise URLError("offline")

    monkeypatch.setattr(watch, "fetch", offline)

    assert watch.main(["--summary", str(tmp_path / "summary.md")]) == 0
    assert "::warning" in capsys.readouterr().out


def test_main_exits_zero_on_a_malformed_tracked_file(tmp_path, monkeypatch, capsys):
    tracked = tmp_path / "tracked.json"
    tracked.write_text("{not json")
    monkeypatch.setattr(watch, "fetch", _fetcher(_real_secdb()))

    assert watch.main(["--tracked", str(tracked), "--summary", str(tmp_path / "s.md")]) == 0
    assert "::warning" in capsys.readouterr().out


def test_annotation_text_is_escaped():
    assert watch.annotation("warning", "T", "a%b\nc") == "::warning title=T::a%25b%0Ac"


@pytest.mark.parametrize(
    "mutation",
    [
        {"schema_version": 2},
        {"distroversion": "v3.23"},
        {"records": []},
        {"records": [{"source": "glib", "repository": "testing", "advisories": ["CVE-1"], "tracking": "x"}]},
        {"records": [{"source": "glib", "repository": "main", "advisories": [], "tracking": "x"}]},
        {"records": [{"source": "glib", "repository": "main", "advisories": ["CVE-1"]}]},
        {
            "records": [
                {"source": "glib", "repository": "main", "advisories": ["CVE-1"], "tracking": "x"},
                {"source": "glib", "repository": "main", "advisories": ["CVE-1"], "tracking": "y"},
            ]
        },
        {"records": [{"source": "glib", "repository": "main", "advisories": ["CVE 1"], "tracking": "x"}]},
    ],
    ids=["schema", "branch", "empty", "repository", "no-advisories", "no-tracking", "duplicate", "spaced-id"],
)
def test_a_malformed_tracked_list_is_rejected(mutation):
    document = {
        "schema_version": 1,
        "distroversion": "v3.24",
        "records": [{"source": "glib", "repository": "main", "advisories": ["CVE-1"], "tracking": "x"}],
    }
    document.update(mutation)
    with pytest.raises(ValueError):
        watch.load_tracked(document)


def test_the_committed_tracked_list_covers_the_waiting_records():
    """The 19 original 4izbc records plus the BusyBox and libxml2 vendor waits."""
    records = watch.load_tracked(json.loads(watch.TRACKED.read_text(encoding="utf-8")))
    pairs = {(record["source"], advisory) for record in records for advisory in record["advisories"]}
    expected = {
        ("cairo", "CVE-2025-50422"),
        ("coreutils", "CVE-2016-2781"),
        ("coreutils", "CVE-2026-56391"),
        ("coreutils", "CVE-2026-56392"),
        ("glib", "CVE-2026-58016"),
        ("tar", "CVE-2025-45582"),
        ("tar", "CVE-2026-18477"),
        ("tar", "CVE-2026-18508"),
        ("busybox", "CVE-2025-60876"),
        ("libxml2", "CVE-2025-8732"),
        ("sqlite", "CVE-2026-119586"),
        *{
            ("sqlite", f"CVE-2026-{number}")
            for number in (119371, 119372, 119373, 119374, 119375, 119376, 119377, 119378, 119379, 119591)
        },
    }
    assert pairs == expected


def test_the_committed_tracked_list_matches_the_recorded_feed():
    """Against the real 2026-12-24 feed, exactly the acknowledged fixes are fixed.

    Those are the SQLite ten (3.54.1-r0), the SQLite CLI CVE-2026-119586
    (3.54.1-r1), GLib CVE-2026-58016 (2.88.4-r1) and BusyBox CVE-2025-60876
    (1.37.0-r35). Every other tracked advisory is still unfixed.
    """
    records = watch.load_tracked(json.loads(watch.TRACKED.read_text(encoding="utf-8")))
    secdb = json.loads(SECDB_MAIN_20261224.read_text(encoding="utf-8"))
    index = _apkindex_archive(APKINDEX_MAIN_20261224.read_text(encoding="utf-8"))

    report = watch.build_report(records, _fetcher(secdb, index))

    fixed = {
        (row["source"], row["advisory"]): row["fixed_versions"]
        for row in report["rows"]
        if row["status"] == "ACKNOWLEDGED_FIXED"
    }
    assert fixed == {
        **{
            ("sqlite", f"CVE-2026-{number}"): ["3.54.1-r0"]
            for number in (119371, 119372, 119373, 119374, 119375, 119376, 119377, 119378, 119379, 119591)
        },
        ("sqlite", "CVE-2026-119586"): ["3.54.1-r1"],
        ("glib", "CVE-2026-58016"): ["2.88.4-r1"],
        ("busybox", "CVE-2025-60876"): ["1.37.0-r35"],
    }
    assert {row["status"] for row in report["rows"]} == {"UNFIXED", "ACKNOWLEDGED_FIXED"}
    assert report["warnings"] == []
    current = {row["source"]: row["current"]["x86_64"] for row in report["rows"]}
    assert current["glib"] == ["2.88.4-r1"]
    assert current["busybox"] == ["1.37.0-r35"]
    assert current["sqlite"] == ["3.54.1-r1"]


def test_the_previous_recorded_feed_reports_the_acknowledged_fixes_absent():
    """On the 2026-12-13 feed the three new acknowledgements are not yet listed.

    That is the state the watch must flag if Alpine ever withdrew a fix.
    """
    records = watch.load_tracked(json.loads(watch.TRACKED.read_text(encoding="utf-8")))

    report = watch.build_report(records, _fetcher(_real_secdb()))

    absent = {
        (row["source"], row["advisory"])
        for row in report["rows"]
        if row["status"] == "ACKNOWLEDGED_FIX_ABSENT"
    }
    assert absent == {
        ("sqlite", "CVE-2026-119586"),
        ("glib", "CVE-2026-58016"),
        ("busybox", "CVE-2025-60876"),
    }
    assert len(report["warnings"]) == 3
