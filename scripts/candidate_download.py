#!/usr/bin/env python3
"""Download an image candidate artifact and prove it arrived whole.

Bead enhancedchannelmanager-wf6dq.30. The Build job uploads each OCI candidate
archive (``ecm-amd64-candidate`` and its siblings) as an Actions artifact, and
every consumer used to fetch it with ``actions/download-artifact``. In Build
run 49150097722 three consumers of ``ecm-amd64-candidate`` failed with
"CANDIDATE DENIED: invalid OCI candidate archive: unexpected end of data"
while the artifact itself was intact. The download had been cut short by a
connection reset, and the pinned download-artifact step still concluded
``success``: its log stops after "Starting download of artifact" with no
digest line, no "Artifact download completed successfully" and no "Total of 1
artifact(s)", so the action's process ended before its own digest comparison
ran. (That comparison only warns on a mismatch in any case.) The candidate
check then read a short file and blamed the candidate.

This module downloads the artifact zip itself and checks it against the size
and SHA-256 digest the artifact service recorded when the Build job uploaded
it (``size_in_bytes`` and ``digest`` on the artifact's REST record). A short,
reset or corrupted download is retried with a fresh request, re-reading the
record and a newly signed blob URL, a bounded number of times. Only a zip that
matches is extracted, and only its one expected member. If no attempt arrives
whole, the error says the download failed, not the candidate.

The GitHub token is sent to api.github.com only. The artifact zip lives at a
pre-signed blob URL that needs no credential, and the redirect to it is read
by hand so the token can never follow it there. Signed URLs are never logged.

Usage (from .github/actions/fetch-candidate):
    candidate_download.py fetch --name ecm-amd64-candidate --dir /tmp \\
        --run-id "$GITHUB_RUN_ID" [--repo owner/name] [--attempts 3]
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Protocol

API = "https://api.github.com"
CANDIDATE_NAME = re.compile(r"^(?P<image>ecm|mcp)-(?P<arch>amd64|arm64)-candidate$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
DEFAULT_ATTEMPTS = 3
BACKOFF_SECONDS = 10
CHUNK = 1 << 20
TIMEOUT_SECONDS = 60


class DownloadError(RuntimeError):
    """The artifact never arrived intact. The candidate was not judged."""


class DownloadAttemptError(RuntimeError):
    """One attempt did not deliver bytes matching the artifact record."""


class ArtifactContentError(RuntimeError):
    """The artifact arrived intact but does not hold the one expected archive."""


@dataclass(frozen=True)
class ArtifactRecord:
    id: int
    name: str
    size: int
    digest: str


class Transport(Protocol):
    def get_json(self, url: str) -> dict: ...

    def redirect_location(self, url: str) -> str: ...

    def open_blob(self, url: str) -> BinaryIO: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface a redirect as an HTTPError instead of following it.

    urllib would otherwise replay the request, Authorization header included,
    against the blob host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class GitHubTransport:
    """The real artifact service: an authenticated API client and a bare blob client."""

    def __init__(self, token: str):
        self._token = token
        self._api = urllib.request.build_opener(_NoRedirect())
        self._blob = urllib.request.build_opener(_NoRedirect())

    def _api_request(self, url: str) -> urllib.request.Request:
        return urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ecm-candidate-download",
            },
        )

    def get_json(self, url: str) -> dict:
        with self._api.open(self._api_request(url), timeout=TIMEOUT_SECONDS) as response:
            return json.load(response)

    def redirect_location(self, url: str) -> str:
        try:
            response = self._api.open(self._api_request(url), timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as redirect:
            if redirect.code not in (301, 302, 303, 307, 308):
                raise
            location = redirect.headers.get("Location", "")
        else:
            response.close()
            raise DownloadAttemptError("the artifact service answered without a download redirect")
        if urllib.parse.urlsplit(location).scheme != "https":
            raise DownloadAttemptError("the artifact service redirected to a non-HTTPS download location")
        return location

    def open_blob(self, url: str) -> BinaryIO:
        request = urllib.request.Request(url, headers={"User-Agent": "ecm-candidate-download"})
        return self._blob.open(request, timeout=TIMEOUT_SECONDS)


def member_for(name: str) -> str:
    """The one archive an image candidate artifact holds, e.g. ecm-amd64.oci.tar."""
    match = CANDIDATE_NAME.fullmatch(name)
    if not match:
        raise ValueError(f"{name!r} is not an image candidate artifact name")
    return f"{match['image']}-{match['arch']}.oci.tar"


def select_artifact(listing: dict, name: str) -> ArtifactRecord:
    """The newest unexpired record named ``name``, with a usable size and digest.

    A rerun Build job uploads again under the same name; its outputs, and so
    the digest the consumer later verifies, come from the newest upload.
    """
    artifacts = listing.get("artifacts") if isinstance(listing, dict) else None
    if not isinstance(artifacts, list):
        raise DownloadAttemptError("the artifact listing is malformed")
    matching = [
        entry
        for entry in artifacts
        if isinstance(entry, dict) and entry.get("name") == name and entry.get("expired") is False
    ]
    if not matching:
        raise DownloadAttemptError(f"no unexpired artifact named {name} in this run")
    newest = max(matching, key=lambda entry: (str(entry.get("created_at") or ""), int(entry.get("id") or 0)))
    size = newest.get("size_in_bytes")
    digest = newest.get("digest")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise DownloadAttemptError(f"artifact {name} has no recorded size")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise DownloadAttemptError(f"artifact {name} has no recorded sha256 digest")
    if not isinstance(newest.get("id"), int):
        raise DownloadAttemptError(f"artifact {name} has no id")
    return ArtifactRecord(id=newest["id"], name=name, size=size, digest=digest)


def _download_once(transport: Transport, repo: str, run_id: str, name: str, zip_path: Path) -> ArtifactRecord:
    query = urllib.parse.urlencode({"name": name, "per_page": 100})
    record = select_artifact(transport.get_json(f"{API}/repos/{repo}/actions/runs/{run_id}/artifacts?{query}"), name)
    location = transport.redirect_location(f"{API}/repos/{repo}/actions/artifacts/{record.id}/zip")
    hasher = hashlib.sha256()
    received = 0
    with transport.open_blob(location) as source, zip_path.open("wb") as target:
        while True:
            chunk = source.read(CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
            target.write(chunk)
            received += len(chunk)
    if received != record.size:
        raise DownloadAttemptError(f"received {received} of {record.size} bytes")
    actual = "sha256:" + hasher.hexdigest()
    if actual != record.digest:
        raise DownloadAttemptError(f"received {received} bytes hashing to {actual}, not the recorded {record.digest}")
    return record


def _extract(zip_path: Path, member: str, destination: Path) -> None:
    partial = destination.with_name(destination.name + ".part")
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = [info.filename for info in archive.infolist()]
            if names != [member]:
                raise ArtifactContentError(f"the artifact holds {names}, expected exactly [{member!r}]")
            info = archive.getinfo(member)
            # ZipExtFile checks the member's CRC-32 when the copy reaches its end.
            with archive.open(info) as source, partial.open("wb") as target:
                shutil.copyfileobj(source, target, CHUNK)
        if partial.stat().st_size != info.file_size:
            raise ArtifactContentError(f"{member} extracted to {partial.stat().st_size} of {info.file_size} bytes")
        os.replace(partial, destination)
    except zipfile.BadZipFile as exc:
        raise ArtifactContentError(f"the artifact zip is unreadable: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)


def fetch(
    transport: Transport,
    *,
    repo: str,
    run_id: str,
    name: str,
    directory: Path,
    attempts: int = DEFAULT_ATTEMPTS,
    sleep: Callable[[float], None] | None = None,
    log: Callable[[str], None] = print,
) -> Path:
    """Download ``name`` from ``run_id`` into ``directory`` and return the archive path."""
    member = member_for(name)
    sleep = sleep or time.sleep
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / member
    zip_path = directory / f".{name}.zip.part"
    destination.unlink(missing_ok=True)
    last = "no attempt was made"
    for attempt in range(1, attempts + 1):
        try:
            record = _download_once(transport, repo, run_id, name, zip_path)
        except (DownloadAttemptError, OSError, http.client.HTTPException, ValueError) as exc:
            # OSError covers urllib's URLError/HTTPError and connection resets;
            # HTTPException covers IncompleteRead; ValueError covers bad JSON.
            zip_path.unlink(missing_ok=True)
            last = _describe(exc)
            if attempt < attempts:
                log(
                    f"::warning::Candidate download attempt {attempt} of {attempts} for {name} "
                    f"did not arrive intact ({last}); retrying with a fresh request"
                )
                sleep(BACKOFF_SECONDS * attempt)
            continue
        try:
            _extract(zip_path, member, destination)
        finally:
            zip_path.unlink(missing_ok=True)
        log(
            f"{name}: downloaded {record.size} bytes matching {record.digest} "
            f"on attempt {attempt} of {attempts}; extracted {destination}"
        )
        return destination
    raise DownloadError(
        f"Candidate download failed: artifact {name} from run {run_id} did not arrive intact "
        f"after {attempts} attempts (last attempt: {last}). This is a download failure, "
        "not a rejected candidate: the archive was never checked. Rerun the job."
    )


def _describe(exc: BaseException) -> str:
    """A one-line reason that never carries a URL (signed blob URLs embed a credential)."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        return f"connection error: {exc.reason}"
    if isinstance(exc, http.client.IncompleteRead):
        return f"connection closed early after {len(exc.partial)} bytes of a read"
    text = str(exc) or type(exc).__name__
    return re.sub(r"https?://\S+", "<url>", text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_parser = commands.add_parser("fetch", help="download a candidate artifact and verify it")
    fetch_parser.add_argument("--name", required=True)
    fetch_parser.add_argument("--dir", required=True, type=Path)
    fetch_parser.add_argument("--run-id", required=True)
    fetch_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    fetch_parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("::error::Candidate download failed: GH_TOKEN is not set, so the artifact record cannot be read")
        return 1
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        print("::error::Candidate download failed: --repo (or GITHUB_REPOSITORY) is not owner/name")
        return 1
    if not args.run_id.isdigit():
        print("::error::Candidate download failed: --run-id is not a workflow run id")
        return 1
    try:
        fetch(
            GitHubTransport(token),
            repo=args.repo,
            run_id=args.run_id,
            name=args.name,
            directory=args.dir,
            attempts=args.attempts,
            log=lambda message: print(message, flush=True),
        )
    except DownloadError as exc:
        print(f"::error::{exc}")
        return 1
    except ArtifactContentError as exc:
        print(f"::error::Candidate artifact {args.name} arrived intact but is not a single candidate archive: {exc}")
        return 1
    except ValueError as exc:
        print(f"::error::Candidate download refused: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
