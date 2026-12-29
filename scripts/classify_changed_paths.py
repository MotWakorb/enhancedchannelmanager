#!/usr/bin/env python3
"""Classify a changed-file set for the CI gates that read it.

Origin: bead enhancedchannelmanager-5rwzy. Extended for the published
user-guide site in bead enhancedchannelmanager-t4d5w, for the docs-only
lane in bead enhancedchannelmanager-wf6dq.29, and for the backend-free
browser specs in bead enhancedchannelmanager-wf6dq.31.

Four verdicts come out of one changed-file set:

    code_paths_changed   at least one changed path is an input to a code gate
    docs_paths_changed   at least one changed path is on the audited docs
                         allowlist, so the tests that read docs must run
    docs_site_affected   something the mkdocs user-guide site is built from
                         changed, so the site needs rebuilding and republishing
    browser_specs_affected
                         something the backend-free Playwright browser specs
                         build or run changed, so those specs must run

Together the first two pick one of three lanes:

    code_paths_changed=true                          full gates (docs tests included)
    code_paths_changed=false, docs_paths_changed=true   docs-only lane
    code_paths_changed=false, docs_paths_changed=false  inert, nothing to run

## Why this exists

`dev` branch protection requires eight status checks; `main` requires a
narrower four (`Backend Tests`, `Frontend Tests`, and the two
`CodeQL Analysis` contexts). Before this script, two workflows could emit
the same required check name on one commit:
`test.yml` ran on `paths-ignore: ['**.md', '.beads/**']` and
`docs-only-pass.yml` ran on `paths: ['**.md', '.beads/**']`. Those filters are
not complements. A pull request that touches BOTH code and Markdown matches
both, so every required context existed twice: once real, once a permanently
green `echo`. Observed live on PR #797, where `Backend Tests` reported
`failure` and `success` on the same commit.

The fix is one source of truth per context. Every job that emits a required
check now runs on every pull request, so the context exists exactly once, and
gates its expensive steps on the output of this classifier. Only an explicitly
inert machine-state change can take the cheap no-op path.

## The code_paths_changed rule

The verdict is false only when EVERY changed path is either an approved root
machine-generated beads state file or on the docs allowlist below. Every
other path is code-gate input, regardless of suffix, case, location, or
intended use. Anything absent, unknown, or ambiguous is treated as code.

## The docs allowlist (bead enhancedchannelmanager-wf6dq.29)

A path is on the docs allowlist only when it is one of:

    CHANGELOG.md                     the root changelog
    docs/**/*.md                     Markdown anywhere under docs/, except
                                     under docs/design/evidence/
    docs/images/**/*.{png,jpg,jpeg,gif,webp}   pictures under docs/images/

Matching is exact and case-sensitive: `docs/X.MD`, `docs/x.markdown`, an
`.svg`, and an image outside docs/images/ all fail toward code. Everything
excluded is excluded because something executes or inventories it:

    mkdocs.yml                  the site definition; its `!!python/name:` tags
                                execute Python during the build
    docs/requirements-docs.txt  the docs toolchain pin
    docs/design/evidence/**     copied into the image by the Dockerfile and
                                read by the source preparers
    docs/sre/prometheus_rules.yaml, docs/schemas/*.json,
    docs/validation/*.py and *.json
                                machine-read data and code that live in docs/
    README.md, any other *.md   read by product tests (README.md by the MCP
                                container-contract test) or inventoried in the
                                application seal (backend/CLAUDE.md,
                                frontend/CLAUDE.md)

None of the allowlisted files is in the application seal
(docker/alpine-native/application-source.json inventories only backend/,
frontend/ and mcp-server/), in sbom/dev, or in the image, and no application
code reads them at runtime. Tests DO read them, so the docs-only lane still
runs every test that reads an allowlisted path: the backend tests marked
`docs_content`, a set the `tests/_docs_lane_guard.py` plugin keeps complete
by failing any unmarked test that opens one.

## The docs_site_affected rule

The published user-guide site is built from a much narrower slice of the tree
than `docs/`: `mkdocs.yml` excludes every internal directory. A change is
site-affecting when ANY changed path is one the site build reads:

    docs/user_guide/**                any published page
    docs/images/user_guide/**         any published screenshot
    docs/index.md                     the site landing page
    mkdocs.yml                        the site definition itself
    docs/requirements-docs.txt        the pinned build toolchain
    .github/workflows/docs-pages.yml  the build-and-deploy workflow

That list used to live in the `paths:` filter of `docs-pages.yml`. It lives
here now, and that workflow reads this output, so there is one definition.

## The browser_specs_affected rule

The non-required `Playwright Browser Specs (no backend)` job in test.yml
builds the frontend and runs the Playwright specs that need no live backend.
A change affects them when ANY changed path is one they build or run:

    frontend/**                       the application they render
    e2e/**                            the specs and their fixtures
    package.json, package-lock.json   the root Playwright toolchain pin
    playwright*  (repository root)    the Playwright configs and their helper
    .github/workflows/test.yml        the workflow that runs them

A backend-only change, and every docs-only or inert change, is not. The job
also requires `code_paths_changed`, so the docs-only lane never runs it.

## Fail-open, never fail-closed

The verdicts fail open in OPPOSITE directions, because their dangerous
answers are opposite.

For `code_paths_changed`, misclassifying code as inert or docs turns a
required check green without running the work it is named for;
misclassifying documentation as code only costs runner minutes. So every ambiguous input (empty file list,
unreadable input) resolves to `code_paths_changed=true`, and callers gate work on
`code_paths_changed != 'false'` so an absent or empty output still runs the real work.

For `docs_site_affected`, the dangerous answer is a `false` that skips a site
rebuild and leaves the published site stale behind the merged content. So
ambiguous input resolves to `docs_site_affected=true`, and `docs-pages.yml`
gates on `!= 'false'` so an absent or empty output still builds.

`docs_paths_changed` fails open to `true` for the same reason: its dangerous
answer is a `false` that skips the doc-content tests. Ambiguous input is
also code, so in practice the full gates run and include those tests.

`browser_specs_affected` fails open to `true` too: a wrong `false` skips the
browser specs, a wrong `true` costs runner minutes.

Either way the script exits 0 unconditionally: a classifier hiccup must never
be able to skip a dependent job by dying.

## Usage

    python scripts/classify_changed_paths.py --files-from changed_files.json
    git diff --name-only --no-renames -z origin/dev...HEAD | \
        python scripts/classify_changed_paths.py --input-format nul

Writes four `key=value` lines to stdout in the form GitHub Actions
`$GITHUB_OUTPUT` consumes:

    code_paths_changed=true|false
    docs_paths_changed=true|false
    docs_site_affected=true|false
    browser_specs_affected=true|false

Consumers must read the key they care about by name, not by line position.
Diagnostics go to stderr so stdout stays machine-parseable.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# The only code-gate exemption is root machine-generated beads state. Beads
# configuration, nested artifacts, documentation, images, and every unknown
# path run the gates.
# The inputs the published user-guide site is built from. This is the list
# `.github/workflows/docs-pages.yml` used to carry in its own `paths:` filter;
# that workflow now reads the `docs_site_affected` output instead, so the
# definition has exactly one home. `.github/workflows/docs-pages.yml` itself
# is on the list because editing the build-and-deploy workflow is a reason to
# re-run it, which is how the original filter behaved.
DOCS_SITE_PREFIXES = (
    "docs/user_guide/",
    "docs/images/user_guide/",
)
DOCS_SITE_FILES = (
    "docs/index.md",
    "mkdocs.yml",
    "docs/requirements-docs.txt",
    ".github/workflows/docs-pages.yml",
)


def normalise_path(path: str) -> str:
    """Return a canonical Git/API path unchanged, or empty when ambiguous.

    POSIX backslash and whitespace are filename bytes, not quoting. Never
    rewrite them into a different repository path. Inputs outside the API/Git
    canonical form fail toward running code gates.
    """
    if not path or path != path.strip():
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return ""
    if path.startswith(("/", "./")) or "//" in path:
        return ""
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return ""
    return path


# The docs-only lane allowlist. See "The docs allowlist" in the module
# docstring for why each excluded neighbour is excluded.
DOCS_LANE_FILES = ("CHANGELOG.md",)
DOCS_LANE_EXCLUDED_PREFIXES = ("docs/design/evidence/",)
DOCS_LANE_IMAGE_PREFIX = "docs/images/"
DOCS_LANE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def is_docs_lane_path(path: str) -> bool:
    """True only for audited documentation that no build, seal or runtime reads."""
    normalised = normalise_path(path)
    if not normalised:
        return False
    if normalised in DOCS_LANE_FILES:
        return True
    if not normalised.startswith("docs/"):
        return False
    if normalised.startswith(DOCS_LANE_EXCLUDED_PREFIXES):
        return False
    if normalised.endswith(".md"):
        return True
    return normalised.startswith(DOCS_LANE_IMAGE_PREFIX) and normalised.endswith(
        DOCS_LANE_IMAGE_SUFFIXES
    )


def is_inert_path(path: str) -> bool:
    """True only for explicitly audited paths that cannot affect code gates."""
    normalised = normalise_path(path)
    if not normalised:
        return False
    if normalised == ".beads/metadata.json":
        return True
    if normalised.startswith(".beads/"):
        name = normalised.removeprefix(".beads/")
        return "/" not in name and (name.endswith(".jsonl") or name.endswith(".jsonl.bak"))
    return False


def classify(paths: list[str]) -> tuple[bool, list[str]]:
    """Return (code_paths_changed, code_paths) for a changed-file set.

    `code_paths` is every path that forced the code verdict, so the caller
    can print the evidence rather than an unexplained boolean.
    """
    if not paths:
        return True, []
    code_paths = [p for p in paths if not is_inert_path(p) and not is_docs_lane_path(p)]
    return bool(code_paths), code_paths


def classify_docs_lane(paths: list[str]) -> tuple[bool, list[str]]:
    """Return (docs_paths_changed, docs_paths) for a changed-file set.

    Fails open to True on an empty or undetermined set: a wrong False skips
    the doc-content tests, whereas a wrong True runs them needlessly.
    """
    if not paths:
        return True, []
    if any(not normalise_path(path) for path in paths):
        return True, []
    docs_paths = [p for p in paths if is_docs_lane_path(p)]
    return bool(docs_paths), docs_paths


def is_docs_site_path(path: str) -> bool:
    """True when changing `path` changes what the mkdocs site publishes."""
    normalised = normalise_path(path)
    if not normalised:
        return False
    if normalised in DOCS_SITE_FILES:
        return True
    return normalised.startswith(DOCS_SITE_PREFIXES)


def classify_docs_site(paths: list[str]) -> tuple[bool, list[str]]:
    """Return (docs_site_affected, site_paths) for a changed-file set.

    Fails open to True on an empty or undetermined set: a missed rebuild
    leaves the published site stale behind merged content, whereas a
    needless rebuild costs a runner minute.
    """
    if not paths:
        return True, []
    # Any invalid path makes both decisions fail safe; it cannot be proved
    # irrelevant to the site from a lossy or ambiguous representation.
    if any(not normalise_path(path) for path in paths):
        return True, []
    site_paths = [p for p in paths if is_docs_site_path(p)]
    return bool(site_paths), site_paths


# The inputs the backend-free Playwright browser specs build or run (bead
# enhancedchannelmanager-wf6dq.31). Root-level `playwright*` files are the
# configs and their base-URL helper; a `playwright*` file anywhere else is not.
BROWSER_SPEC_PREFIXES = ("frontend/", "e2e/")
BROWSER_SPEC_FILES = (
    "package.json",
    "package-lock.json",
    ".github/workflows/test.yml",
)
BROWSER_SPEC_ROOT_STEM = "playwright"


def is_browser_spec_path(path: str) -> bool:
    """True when changing `path` can change what the browser specs see."""
    normalised = normalise_path(path)
    if not normalised:
        return False
    if normalised in BROWSER_SPEC_FILES:
        return True
    if "/" not in normalised and normalised.startswith(BROWSER_SPEC_ROOT_STEM):
        return True
    return normalised.startswith(BROWSER_SPEC_PREFIXES)


def classify_browser_specs(paths: list[str]) -> tuple[bool, list[str]]:
    """Return (browser_specs_affected, browser_paths) for a changed-file set.

    Fails open to True on an empty or undetermined set: a wrong False skips
    the browser specs, whereas a wrong True costs runner minutes.
    """
    if not paths:
        return True, []
    if any(not normalise_path(path) for path in paths):
        return True, []
    browser_paths = [p for p in paths if is_browser_spec_path(p)]
    return bool(browser_paths), browser_paths


def _parse_json_paths(raw: bytes) -> list[str] | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, list) or not payload:
        return None
    if not all(isinstance(path, str) and normalise_path(path) for path in payload):
        return None
    return payload


def _parse_envelope_paths(raw: bytes) -> list[str] | None:
    """Parse API acquisition output only when its file set is known complete."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"complete", "paths"}:
        return None
    if payload["complete"] is not True:
        return None
    paths = payload["paths"]
    if not isinstance(paths, list) or not paths:
        return None
    if not all(isinstance(path, str) and normalise_path(path) for path in paths):
        return None
    return paths


def _parse_git_z_paths(raw: bytes) -> list[str] | None:
    if not raw or not raw.endswith(b"\0"):
        return None
    fields = raw[:-1].split(b"\0")
    try:
        paths = [field.decode("utf-8") for field in fields]
    except UnicodeDecodeError:
        return None
    if not paths or not all(normalise_path(path) for path in paths):
        return None
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Classify a changed-file set for the CI gates, and emit "
            "code_paths_changed, docs_paths_changed, docs_site_affected and "
            "browser_specs_affected (each true|false) for GitHub Actions."
        )
    )
    parser.add_argument(
        "--files-from",
        type=Path,
        default=None,
        help="File holding a UTF-8 JSON array of changed paths. Defaults to stdin.",
    )
    parser.add_argument(
        "--input-format",
        choices=("json", "nul", "envelope"),
        default="json",
        help=(
            "Input encoding: a JSON path array (default), NUL-delimited paths, "
            "or an API completeness envelope."
        ),
    )
    args = parser.parse_args(argv)

    if args.input_format == "nul" and args.files_from is not None:
        paths = None
    elif args.files_from is None:
        raw = sys.stdin.buffer.read()
        if args.input_format == "nul":
            paths = _parse_git_z_paths(raw)
        elif args.input_format == "envelope":
            paths = _parse_envelope_paths(raw)
        else:
            paths = _parse_json_paths(raw)
    else:
        try:
            raw = args.files_from.read_bytes()
            paths = (
                _parse_envelope_paths(raw)
                if args.input_format == "envelope"
                else _parse_json_paths(raw)
            )
        except OSError as error:
            print(
                f"::warning::could not read {args.files_from}: {error}. "
                f"Treating the change as code so every gate runs, and as "
                f"site-affecting so the docs site still rebuilds.",
                file=sys.stderr,
            )
            print("code_paths_changed=true")
            print("docs_paths_changed=true")
            print("docs_site_affected=true")
            print("browser_specs_affected=true")
            return 0
    if paths is None:
        print(
            "::warning::changed-path input was incomplete, undetermined, malformed, "
            "empty, or noncanonical. Treating the change as code and site-affecting.",
            file=sys.stderr,
        )
        print("code_paths_changed=true")
        print("docs_paths_changed=true")
        print("docs_site_affected=true")
        print("browser_specs_affected=true")
        return 0
    code_paths_changed, code_paths = classify(paths)
    docs_paths_changed, docs_paths = classify_docs_lane(paths)
    docs_site_affected, site_paths = classify_docs_site(paths)
    browser_specs_affected, browser_paths = classify_browser_specs(paths)

    if not code_paths_changed and docs_paths_changed:
        print(
            f"{len(paths)} changed path(s), all on the docs or inert allowlists, "
            f"{len(docs_paths)} of them documentation. This is the docs-only lane: "
            f"code gates and image builds have nothing to analyse, the "
            f"doc-content tests and the strict site build run.",
            file=sys.stderr,
        )
    elif not code_paths_changed:
        print(
            f"{len(paths)} changed path(s), all on the explicit inert allowlist. "
            f"Code gates have nothing to analyse.",
            file=sys.stderr,
        )
    else:
        preview = ", ".join(code_paths[:10])
        if len(code_paths) > 10:
            preview += f", and {len(code_paths) - 10} more"
        print(
            f"{len(code_paths)} code-gate path(s) changed: {preview}",
            file=sys.stderr,
        )

    if site_paths:
        site_preview = ", ".join(site_paths[:10])
        if len(site_paths) > 10:
            site_preview += f", and {len(site_paths) - 10} more"
        print(
            f"{len(site_paths)} path(s) feed the published user-guide site: "
            f"{site_preview}",
            file=sys.stderr,
        )
    else:
        print(
            "No changed path feeds the published user-guide site.",
            file=sys.stderr,
        )

    if browser_paths:
        browser_preview = ", ".join(browser_paths[:10])
        if len(browser_paths) > 10:
            browser_preview += f", and {len(browser_paths) - 10} more"
        print(
            f"{len(browser_paths)} path(s) feed the backend-free browser specs: "
            f"{browser_preview}",
            file=sys.stderr,
        )
    else:
        print(
            "No changed path feeds the backend-free browser specs.",
            file=sys.stderr,
        )

    print(f"code_paths_changed={'true' if code_paths_changed else 'false'}")
    print(f"docs_paths_changed={'true' if docs_paths_changed else 'false'}")
    print(f"docs_site_affected={'true' if docs_site_affected else 'false'}")
    print(f"browser_specs_affected={'true' if browser_specs_affected else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
