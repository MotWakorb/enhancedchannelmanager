#!/usr/bin/env python3
"""Report, never block, when Alpine ships a fix for a tracked advisory.

Bead enhancedchannelmanager-da8kc. ECM waits for Alpine's own stable fixes
rather than building patched providers (project policy: no new owned native
providers; this script only reports), so a set of
vendor-unfixed advisories stays tracked in ``alpine_tracked_advisories.json``.
This script compares that list with Alpine v3.24's fixed-only security
database (secdb) and the current package versions in the signed repository
index, and says which tracked advisories Alpine now marks fixed. A fix is the
signal for the owning bead to bump, rebuild and verify on both architectures;
it is not clearance by itself.

The script always exits 0. A network failure, an HTTP error, a malformed feed
or a malformed tracked list becomes a warning, never a failure. It writes
GitHub workflow annotations to stdout and a Markdown table to the step
summary. The APKINDEX signature is not verified here: the versions are for
the report only and nothing is installed or trusted from them.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tarfile
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alpine_advisory_snapshot import decode_secdb  # noqa: E402
from verify_alpine_external_sources import unique  # noqa: E402

TRACKED = Path(__file__).with_name("alpine_tracked_advisories.json")
DISTROVERSION = "v3.24"
REPOSITORIES = ("main", "community")
ARCHES = ("x86_64", "aarch64")
SECDB_URL = "https://secdb.alpinelinux.org/" + DISTROVERSION + "/{repository}.json"
INDEX_URL = (
    "https://dl-cdn.alpinelinux.org/alpine/" + DISTROVERSION + "/{repository}/{arch}/APKINDEX.tar.gz"
)
MAXIMUM_BYTES = 32 * 1024**2
TIMEOUT_SECONDS = 60
# Version "0" in secdb records an advisory Alpine considers not applicable.
NOT_AFFECTED_VERSION = "0"
_ADVISORY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")

# Statuses that need a person to look.
ATTENTION = {"NEWLY_FIXED", "NOT_AFFECTED_CLAIM", "ACKNOWLEDGED_FIX_ABSENT"}


def fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "ecm-alpine-advisory-watch"})
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 (fixed https URLs)
        body = response.read(MAXIMUM_BYTES + 1)
    if len(body) > MAXIMUM_BYTES:
        raise ValueError(f"response larger than {MAXIMUM_BYTES} bytes")
    return body


def load_tracked(document: object) -> list[dict]:
    """Validate the tracked list; raise ValueError on any other shape."""
    if not (
        isinstance(document, dict)
        and document.get("schema_version") == 1
        and document.get("distroversion") == DISTROVERSION
        and isinstance(document.get("records"), list)
        and document["records"]
    ):
        raise ValueError("tracked list needs schema_version 1, distroversion v3.24 and records")
    seen: set[tuple[str, str]] = set()
    records = []
    for record in document["records"]:
        if not isinstance(record, dict) or not set(record) <= {
            "source",
            "repository",
            "advisories",
            "tracking",
            "acknowledged_fixed_version",
            "note",
        }:
            raise ValueError(f"tracked record has unknown fields: {record!r}")
        source = record.get("source")
        advisories = record.get("advisories")
        acknowledged = record.get("acknowledged_fixed_version")
        if not (
            isinstance(source, str)
            and source
            and record.get("repository") in REPOSITORIES
            and isinstance(record.get("tracking"), str)
            and record["tracking"]
            and isinstance(advisories, list)
            and advisories
            and all(isinstance(a, str) and _ADVISORY_ID.fullmatch(a) for a in advisories)
            and (acknowledged is None or isinstance(acknowledged, str) and acknowledged)
        ):
            raise ValueError(f"malformed tracked record: {record!r}")
        for advisory in advisories:
            if (source, advisory) in seen:
                raise ValueError(f"{advisory} is tracked twice for {source}")
            seen.add((source, advisory))
        records.append(record)
    return records


def _fixes(raw: bytes, repository: str) -> dict[str, list[tuple[str, list[str]]]]:
    """Source package -> [(fixed version, raw advisory entries)] from secdb."""
    try:
        document = json.loads(raw, object_pairs_hook=unique)
        decoded = decode_secdb(document, repository)
    except (ValueError, RecursionError, TypeError, KeyError) as exc:
        raise ValueError(f"malformed secdb {repository}.json: {exc}") from exc
    fixes: dict[str, list[tuple[str, list[str]]]] = {}
    for record in decoded["fix_records"]:
        fixes.setdefault(record["source"], []).append(
            (record["fixed_version"], record["advisories"])
        )
    return fixes


def _index_versions(raw: bytes) -> dict[str, set[str]]:
    """Origin (source package) -> versions, from an APKINDEX.tar.gz."""
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            member = archive.extractfile("APKINDEX")
            if member is None:
                raise ValueError("APKINDEX member is not a regular file")
            text = member.read(MAXIMUM_BYTES + 1).decode("utf-8")
    except (tarfile.TarError, KeyError, OSError, EOFError, UnicodeDecodeError) as exc:
        raise ValueError(f"unreadable APKINDEX: {exc}") from exc
    versions: dict[str, set[str]] = {}
    for block in text.split("\n\n"):
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        origin, version = fields.get("o") or fields.get("P"), fields.get("V")
        if origin and version:
            versions.setdefault(origin, set()).add(version)
    if not versions:
        raise ValueError("APKINDEX lists no packages")
    return versions


def _matches(entries: list[str], advisory: str) -> bool:
    # Entries can be composite ("CVE-2021-27219 GHSL-2021-045"); compare tokens.
    return any(advisory in entry.split() for entry in entries)


def classify(record: dict, advisory: str, fixes: list[tuple[str, list[str]]]) -> dict:
    versions = sorted(
        {version for version, entries in fixes if _matches(entries, advisory)}
    )
    fixed = [version for version in versions if version != NOT_AFFECTED_VERSION]
    acknowledged = record.get("acknowledged_fixed_version")
    if fixed:
        status = "ACKNOWLEDGED_FIXED" if fixed == [acknowledged] else "NEWLY_FIXED"
    elif NOT_AFFECTED_VERSION in versions:
        status = "NOT_AFFECTED_CLAIM"
    elif acknowledged:
        status = "ACKNOWLEDGED_FIX_ABSENT"
    else:
        status = "UNFIXED"
    return {"status": status, "fixed_versions": fixed}


def _warning(title: str, message: str) -> dict:
    return {"title": title, "message": message}


def build_report(records: list[dict], fetcher=None) -> dict:
    fetcher = fetcher or fetch
    warnings: list[dict] = []
    repositories = sorted({record["repository"] for record in records})
    fixes: dict[str, dict | None] = {}
    current: dict[tuple[str, str], dict | None] = {}
    for repository in repositories:
        url = SECDB_URL.format(repository=repository)
        try:
            fixes[repository] = _fixes(fetcher(url), repository)
        except ValueError as exc:
            fixes[repository] = None
            warnings.append(_warning("Alpine advisory watch: feed problem", str(exc)))
        except Exception as exc:  # noqa: BLE001 (network errors of every kind are warnings)
            fixes[repository] = None
            warnings.append(
                _warning(
                    "Alpine advisory watch: feed problem",
                    f"could not fetch {url}: {type(exc).__name__}: {exc}",
                )
            )
        for arch in ARCHES:
            url = INDEX_URL.format(repository=repository, arch=arch)
            try:
                current[(repository, arch)] = _index_versions(fetcher(url))
            except Exception as exc:  # noqa: BLE001
                current[(repository, arch)] = None
                warnings.append(
                    _warning(
                        "Alpine advisory watch: index problem",
                        f"could not read the {repository}/{arch} APKINDEX ({url}): "
                        f"{type(exc).__name__}: {exc}",
                    )
                )

    rows = []
    for record in records:
        repository, source = record["repository"], record["source"]
        versions = {
            arch: (
                None
                if current[(repository, arch)] is None
                else sorted(current[(repository, arch)].get(source, set()))
            )
            for arch in ARCHES
        }
        for advisory in record["advisories"]:
            if fixes[repository] is None:
                result = {"status": "UNKNOWN", "fixed_versions": []}
            else:
                result = classify(record, advisory, fixes[repository].get(source, []))
            row = {
                "advisory": advisory,
                "source": source,
                "repository": repository,
                "tracking": record["tracking"],
                "current": versions,
                **result,
            }
            rows.append(row)
            if row["status"] in ATTENTION:
                warnings.append(_row_warning(row, record))
    return {"rows": rows, "warnings": warnings}


def _current_text(current: dict) -> str:
    return ", ".join(
        f"{arch} {'unavailable' if versions is None else ' / '.join(versions) or 'not in index'}"
        for arch, versions in current.items()
    )


def _row_warning(row: dict, record: dict) -> dict:
    where = f"{row['advisory']} ({row['source']}, {row['repository']})"
    if row["status"] == "NEWLY_FIXED":
        return _warning(
            "Alpine fix available",
            f"{where}: Alpine {DISTROVERSION} secdb lists a fix in "
            f"{', '.join(row['fixed_versions'])}; current {_current_text(row['current'])}. "
            f"Bump, rebuild and verify on both architectures: {row['tracking']}.",
        )
    if row["status"] == "NOT_AFFECTED_CLAIM":
        return _warning(
            "Alpine marks a tracked advisory not affected",
            f"{where}: Alpine {DISTROVERSION} secdb now lists it under version 0 "
            f"(not affected). That is not a fix; review it under {row['tracking']}.",
        )
    return _warning(
        "Acknowledged Alpine fix no longer listed",
        f"{where}: the acknowledged fix {record.get('acknowledged_fixed_version')} is no "
        f"longer in Alpine {DISTROVERSION} secdb; review it under {row['tracking']}.",
    )


def annotation(level: str, title: str, message: str) -> str:
    def escape(text: str) -> str:
        return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    return f"::{level} title={escape(title).replace(',', '%2C').replace(':', '%3A')}::{escape(message)}"


def render_summary(report: dict) -> str:
    attention = [row for row in report["rows"] if row["status"] in ATTENTION]
    lines = [
        f"## Alpine {DISTROVERSION} fixes for tracked advisories",
        "",
        "Report only; this job never fails. A fix is the signal to bump, rebuild and "
        "verify under the tracking bead, not clearance by itself.",
        "",
    ]
    if attention:
        lines.append(f"**{len(attention)} tracked advisories need attention.**")
    elif any(row["status"] == "UNKNOWN" for row in report["rows"]):
        lines.append("**The check could not complete; see the warnings below.**")
    else:
        lines.append("No tracked advisory has a new Alpine fix.")
    lines += [
        "",
        "| Advisory | Package | Status | Fixed in | Current | Tracking |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in sorted(
        report["rows"], key=lambda r: (r["status"] not in ATTENTION, r["source"], r["advisory"])
    ):
        lines.append(
            f"| {row['advisory']} | {row['source']} ({row['repository']}) | {row['status']} "
            f"| {', '.join(row['fixed_versions']) or '-'} | {_current_text(row['current'])} "
            f"| {row['tracking']} |"
        )
    if report["warnings"]:
        lines += ["", "### Warnings", ""]
        lines += [f"- {warning['title']}: {warning['message']}" for warning in report["warnings"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tracked", type=Path, default=TRACKED)
    parser.add_argument(
        "--summary",
        type=Path,
        default=Path(os.environ["GITHUB_STEP_SUMMARY"])
        if os.environ.get("GITHUB_STEP_SUMMARY")
        else None,
    )
    args = parser.parse_args(argv)
    try:
        records = load_tracked(json.loads(args.tracked.read_text(encoding="utf-8")))
        report = build_report(records, fetch)
    except Exception as exc:  # noqa: BLE001 (this report must never fail the run)
        report = {
            "rows": [],
            "warnings": [
                _warning(
                    "Alpine advisory watch did not run",
                    f"{type(exc).__name__}: {exc}",
                )
            ],
        }
    for warning in report["warnings"]:
        print(annotation("warning", warning["title"], warning["message"]))
    summary = render_summary(report)
    print(summary)
    if args.summary is not None:
        try:
            with args.summary.open("a", encoding="utf-8") as handle:
                handle.write(summary)
        except OSError as exc:
            print(annotation("warning", "Alpine advisory watch", f"summary not written: {exc}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
