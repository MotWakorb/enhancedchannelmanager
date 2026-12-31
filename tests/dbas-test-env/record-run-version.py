#!/usr/bin/env python3
"""Record which Dispatcharr a throwaway-harness run actually ran against.

Bead enhancedchannelmanager-h7xxj.3. The compose files in this directory
default to Dispatcharr 0.35.1 by digest, but an override (DISPATCHARR_IMAGE)
or a stale container can still put a different build behind the port. A run
that cannot name its Dispatcharr is not a result, so every run calls this
first and keeps the file it writes WITH THE RUN'S OUTPUT (never in the repo):

    python3 record-run-version.py http://127.0.0.1:9591 <run-output-dir> \
        [--container zz-throwaway-dbas-testenv-dispatcharr-web-1]

It reads GET /api/core/version/ (public, no credentials), parses the
``version`` field, and writes ``dispatcharr-version.json`` holding the literal
response body, the parsed version, the image reference the compose default or
override names, and, when ``--container`` is given, the image id and repo
digests docker reports for that running container.

Exit status: 0 recorded; 2 the version could not be read or parsed (nothing is
written, so a missing file can never be mistaken for a recorded one).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import subprocess
import sys
import urllib.request

DEFAULT_IMAGE = (
    "ghcr.io/dispatcharr/dispatcharr@sha256:"
    "0885574e929b77e7b7d2f5ab9715b0b731dc84757411a9543aeb6acef35673f5"
)


def parse_version(body: bytes) -> str:
    """Return the ``version`` field of a /api/core/version/ body, or raise."""
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("version response is not a JSON object")
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version response has no non-empty 'version' string")
    return version.strip()


def container_image(container: str) -> dict:
    """Image id and repo digests of a running container, as docker reports them."""
    image_id = subprocess.run(
        ["docker", "inspect", "--format", "{{.Image}}", container],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    digests = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    return {"container": container, "image_id": image_id, "repo_digests": json.loads(digests)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    parser.add_argument("out_dir")
    parser.add_argument("--container")
    args = parser.parse_args(argv)

    url = args.base_url.rstrip("/") + "/api/core/version/"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - local throwaway URL
            body = resp.read()
        version = parse_version(body)
    except Exception as exc:  # noqa: BLE001 - any failure means "not recorded"
        print(f"[record-run-version] FAILED to read a version from {url}: {exc}", file=sys.stderr)
        return 2

    record = {
        "recorded_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "base_url": args.base_url,
        "version": version,
        "version_response": json.loads(body.decode("utf-8")),
        "image_requested": os.environ.get("DISPATCHARR_IMAGE") or DEFAULT_IMAGE,
    }
    if args.container:
        record["running_image"] = container_image(args.container)

    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / "dispatcharr-version.json"
    target.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    print(f"[record-run-version] Dispatcharr {version} at {args.base_url} -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
