# Secret scanning in CI

Bead `enhancedchannelmanager-f4ohc`, from the 9naez post-mortem. An 8-digit M3U
provider password and a provider's full Xtream Codes URL reached the public
history as test fixtures and CHANGELOG sample data (beads `9naez`, `9w61z`).
GitHub's secret scanning did not catch either: an 8-digit number is not a
vendor token.

## What runs, and where

`scripts/secret_scan.py` scans every tracked file (`git ls-files`). It runs as
the last step of the **Backend Tests** job in `.github/workflows/test.yml`,
which is a required check on `dev` and `main`, so a finding blocks the merge.
The step runs on every change, in every lane: full suite, docs-only and inert
(`.beads` only). Those last two are where pasted sample data and bead notes
land, so the scan cannot be gated on the changed-path classifier. It runs under
`!cancelled()`, so it still reports when pytest failed earlier in the job.

It is a step in the existing required job, not a new job, because a new job
would not block anything until someone added it to branch protection, and a
pytest alone would not run in the docs-only or inert lanes.

Two layers:

| Layer | Finds | Configured by |
|-|-|-|
| detect-secrets 1.5.0 (the version `test.yml` already pins) | Generic shapes: keyword assignments, high-entropy strings, private keys, AWS keys, JWTs, `user:pass@` URLs | `.secrets.baseline` |
| ECM rules | `xtream-url`: credentials in a URL (`user:pass@host`, `/get.php?...&password=`, `/live/`, `/movie/`, `/series/`, or `host:port/<user>/<pass>/<id>`) on a host not reserved for documentation or testing. `numeric-password`: a password-keyed run of 6 or more digits, whatever the host. `webhook-token`: Discord webhooks and bot tokens, Telegram bot tokens, Slack webhooks and `xox` tokens | `ECM_ALLOWLIST` in `scripts/secret_scan.py` |

Reserved hosts: anything under `example`, `example.com`, `example.net`,
`example.org`, `invalid`, `test`, `localhost`, `local` or `internal`, the
documentation and loopback address ranges (`192.0.2.0/24`, `198.51.100.0/24`,
`203.0.113.0/24`, `2001:db8::/32`, `127.0.0.0/8`), single-label names
(`dispatcharr`, `host`) and templated placeholders. Private ranges such as
`10.0.0.0/8` are not reserved: a real operator's LAN credentials are still
credentials.

`backend/tests/security/test_f4ohc_secret_scan.py` runs the ECM layer over the
tree in the normal suite and the docs-only lane, and proves every rule on
planted, made-up values.

Output is the rule or type and `path:line`, never the value. The CI log of a
public repository is public, and a hash of a short secret is as good as the
secret.

## Running it locally

```bash
python -m pip install detect-secrets==1.5.0   # once, in any virtualenv
python scripts/secret_scan.py                  # both layers, as CI runs it
python scripts/secret_scan.py --layer ecm      # stdlib only, about 15 seconds
```

The detect-secrets layer takes about a minute on four cores.

## When the scan fails

First decide whether the value is real. If it was read from a live system, a
backup, a provider URL or a container, it is real: remove it, rotate it, and
tell the PO by location only (see "No Real Credentials, Anywhere We Write" in
`CLAUDE.md`). A history rewrite does not reach forks, pull refs or caches.

If it is a made-up fixture, prefer changing the fixture so it no longer
matches: move a URL to a reserved host (`provider.invalid`), make a numeric
password obviously fake or non-numeric, or put `fake` or `test` in a token.
Only when the shape itself is what a test needs, record it as reviewed:

### detect-secrets: updating the baseline

```bash
detect-secrets scan --baseline .secrets.baseline
```

This adds new findings and keeps the existing review marks and settings. Then
open every entry that has no `"is_secret"` key, look at the line it names, and
set `"is_secret": false` only if it is not a credential. The scan fails on any
entry that is not marked `false`, so an unreviewed baseline cannot pass. Do not
run `detect-secrets audit` in CI or paste its output anywhere: it prints
values.

The baseline excludes content digests by exact shape (SHA-1, SHA-256 and
SHA-512 hex, and APK `Q1...=` checksums) and the vendored PyPI JSON under
`docker/python-third-party/artifact-index/*.pypi.json`. Those two exclusions
cover about 22,000 hashes in this repository's provenance manifests, and
`test_f4ohc_secret_scan.py` pins them so they cannot quietly widen. A 32-character
hex run stays in scope: that is the shape of an Emby or Jellyfin API key.

Findings match the baseline by file, type and hash, not by line, so moving
code never fails the scan. Regenerating from scratch is a review of every
entry again, not a shortcut.

### ECM rules: updating the allowlist

Add an entry to `ECM_ALLOWLIST` in `scripts/secret_scan.py`:

```python
("backend/tests/routers/test_example.py", "xtream-url"): (
    2,
    "made-up Xtream URLs on a provider.tv host; the parser under test needs a real TLD",
),
```

The key is the path and rule; the value is how many findings of that rule the
file may contain, and why they are benign. A further match in the same file
fails the scan. Keep the list small: the test caps it at ten entries, and each
entry names a real file.

## Not covered

- History. The scan reads the current tree. Values already in past commits stay
  there; rotation is the only remedy for those.
- Binary files, which both layers skip.
- GitHub's non-provider secret-scanning patterns. Turning them on is a
  repository setting, left to the PO.
