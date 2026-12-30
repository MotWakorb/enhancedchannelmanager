# Shipping Workflow

## When User Says "Ship the Fix"

Follow these steps in order:

### 1. Run Quality Gates (MANDATORY)

```bash
# Backend (if backend changed)
.venv/bin/python -m py_compile backend/main.py
scripts/backend-gate.sh

# Frontend (if frontend changed)
cd frontend && npm test && npm run build
```

`scripts/backend-gate.sh` is **the** backend gate — the same invocation CI runs to decide the PR, held there by `backend/tests/unit/test_backend_gate_contract.py`. Do not substitute a hand-typed pytest command: the two that used to circulate differed by 72 collected tests. It also pins the project interpreter, because ambient `python` resolves an older `cryptography` and silently self-skips 9 TLS tests instead of failing, so a green gate can mean 9 fewer tests ran than the command implies. Pin the venv for `py_compile` too. See [`docs/testing.md`](testing.md#what-the-backend-gate-runs).

`scripts/backend-gate.sh --subset <files>` is for focused runs and is not the gate. Name explicit test files. It refuses, before pytest starts, an empty argument, `.`, `tests`, the backend directory, and any path under `tests/e2e`, and it always passes `--ignore=tests/e2e`. Those refusals exist because an empty trailing argument once collected the whole tree and ran `backend/tests/e2e` against the operator's live ECM. The gate's `ecm_e2e_guard` pytest plugin also fails any run that would collect `tests/e2e` without `--allow-live-e2e`, and the suite is not collected unless `ECM_E2E_LIVE=1` is set. Never run it as part of shipping verification. See [`docs/testing.md`](testing.md#the-live-backend-e2e-suite).

**CRITICAL**: If syntax checks or tests fail, fix errors before proceeding. Never commit broken code.

> **Deploying to the dev container** (the local edit→deploy→verify loop, separate from this PR flow): use `scripts/deploy-frontend.sh` for the frontend. It clears stale `/app/static/assets/*` before copying, which a hand-run `docker cp` skips. See CLAUDE.md → "Container-First Development".

### 2. Update the Bead

```bash
bd update <id> --description "Detailed description of changes made"
```

### 3. Increment the Version

#### 3a. First decide whether this change gets a version bump at all

**Not every change does.** Two kinds of change carry no build to advance: one containing only approved root machine-generated `.beads` state, and one confined to the audited **docs allowlist** (the docs-only lane, bead `enhancedchannelmanager-wf6dq.29`). Every other path requires a bump.

The docs allowlist, as `scripts/classify_changed_paths.py` defines it:

| On the allowlist | Not on it (a change here is code) |
| --- | --- |
| `CHANGELOG.md` | `mkdocs.yml`, `docs/requirements-docs.txt`, `.github/workflows/docs-pages.yml` |
| any `*.md` under `docs/` | anything under `docs/design/evidence/` (the image build copies it) |
| `*.png`, `*.jpg`, `*.jpeg`, `*.gif`, `*.webp` under `docs/images/` | `docs/sre/prometheus_rules.yaml`, `docs/schemas/*.json`, `docs/validation/*.py` and `*.json` |
| | `README.md` and every `*.md` outside `docs/` (product tests read `README.md`; the seal inventories `backend/CLAUDE.md` and `frontend/CLAUDE.md`) |
| | an `.svg`, an image outside `docs/images/`, `.MD`, `.markdown`, anything else |

None of the allowlisted files is in the application seal, in `sbom/dev`, or in the image, and no application code reads them, so a docs-only change has no version, seal record or SBOM to advance.

**Bump on every delivery** that is not inert or docs-only, including UI/CSS repairs and corrective follow-ups; a previous delivery's bump does not cover the next one. Before committing, compare against current `origin/dev` and increment its zero-padded `BUILD` suffix for the same target release. Do not reuse a build number. This is a manual checklist requirement, not an advancement gate.

The rule is mechanical and you can apply it from what you edited, without running anything:

| Every file you changed | What to do |
| --- | --- |
| every path is on the inert allowlist | **Do not bump.** Skip 3b entirely, leave all three touchpoints untouched, and go to step 4. |
| every path is on the docs or inert allowlist, at least one docs | **Docs-only lane. Do not bump**, add no seal record, do not regenerate `sbom/dev`. Skip 3b and go to step 4. A `CHANGELOG.md` entry is optional and, if you add one, goes under `[Unreleased]` with no build number. |
| any other path is in the set | Bump all three, per 3b below, with the seal record and SBOM. |

**"Documentation-only" is not a judgement call.** `scripts/classify_changed_paths.py` is the arbiter, and one path off the allowlists anywhere in the set makes the whole change code, no matter how small. A mixed docs-and-code change is a code change and gets every gate.

**You cannot run that arbiter yet, and that is deliberate.** It reads the branch's committed diff against `origin/dev`, and at this step the branch does not exist: it is created and committed in [step 6](#6-commit-and-open-the-pr). Run it there and nowhere else. Running it here returns `code_paths_changed=true` for *every* change, because the diff is empty and an empty changed-file set is classified as code. That answer looks like a verdict and is not one, and acting on it would bump every documentation PR exactly as the pre-carve-out document did.

So the mechanical confirmation happens at **[step 6a](#6a-confirm-the-bump-decision-before-opening-the-pr)**, after the commit and before `gh pr create`. It is a checkpoint that can send you back here, not a formality.

> **Why the order matters.** A version touchpoint is a source file. If you bump first and classify afterwards, the diff contains `frontend/package.json`, `backend/main.py` and `backend/routers/backup.py`, the verdict is `code_paths_changed=true`, and the bump has justified itself. Nothing downstream ever contradicts you, because by then the change really is a code change. That self-justifying loop is how 15 of 40 consecutive merged PRs carried a version bump for changes that were nothing but Markdown.

Nothing downstream will ask an inert or docs-only PR for a bump. The `Version Consistency` job, `scripts/check_version_advances.py`, `scripts/check_version_consistency.py` and the local `version-advance-guard` PreToolUse hook have all been removed.

Be precise about what that leaves, because the two halves of the rule are not in the same state:

- **Whether to bump** — the decision made in this step — is a **convention you follow by hand**. No check enforces it and no check will tell you that you got it wrong.
- **Bumping all three touchpoints together**, once you have decided to bump, **is** enforced — by the backend pytest suite, not by a CI job. See [3b](#3b-bump-the-three-touchpoints-code-changes-only).

#### 3b. Bump the three touchpoints (code changes only)

The version literal is hand-edited in **three** files, and all three must move in lockstep. See [`docs/versioning.md`](versioning.md#touchpoints) → Touchpoints for the canonical list. **Lockstep is enforced**, by `backend/tests/unit/test_version_touchpoint_consistency.py` in the backend suite: bump two of the three and the Backend Tests check goes red naming the file you missed. Note what that does *and does not* cover — it checks the touchpoints **agree**, never that you **bumped** them. Skipping the bump entirely on a change that earns one still merges silently (see the paragraph above), and still surfaces later as a wrong version string in the UI, the backup artifact, or the published image marker.

| File | Identifier to change |
| --- | --- |
| `frontend/package.json` | `"version"` (canonical source) |
| `backend/routers/backup.py` | `APP_VERSION` |
| `backend/main.py` | `version=` kwarg to `FastAPI(...)` |

Bump all three to the same string, using bug fix build number format (e.g., `0.12.0-0014`).

Verify locally before pushing. There is no consistency script any more, so read the three literals yourself and confirm they are byte-identical:
```bash
grep -m1 '"version"' frontend/package.json
grep -m1 'APP_VERSION' backend/routers/backup.py
grep -m1 'version=' backend/main.py
cd frontend && npm run build
```

The version-bump commit lands via PR like every other change to `dev`. The branch protection rule applies regardless of how trivial the diff is. This was surfaced by `bd-i6a1m`'s tag-stone bump (commit `c479b99a`, `0.16.0-0058 → 0.16.0-0059`), which was rejected on direct push and had to merge via [PR #175](https://github.com/MotWakorb/enhancedchannelmanager/pull/175). Tag-stone bumps follow the same §6 PR flow as feature work; there is no fast-path exemption.

**Alpine source preflight is separate from version agreement.** The three version
files are also exact byte/mode inputs in
`docker/alpine-native/application-source.json`. After an approved application
edit or version bump, review the complete inventory, update only the changed
files' SHA-256 values (and executable flags only if intentionally changed), then
update that manifest's exact `MANIFEST_SHA256` pin in
`scripts/verify_alpine_application_source.py`. The verifier intentionally has no
automatic resealing command: keep the file set and compatibility records intact,
and never exempt or normalize version declarations. Run the actual native-CI
preflight before compilation, with a fresh evidence path:

```bash
python3 scripts/verify_alpine_application_source.py --output-file <fresh-evidence-path>
scripts/backend-gate.sh --subset tests/unit/test_version_touchpoint_consistency.py tests/unit/test_verify_alpine_application_source.py
```

The latter module exercises the real evidence-producing CLI and rejects stale
version bytes at each touchpoint. Both run in a working checkout: when the
root is a git work tree, the verifier skips untracked files that a committed,
unmodified `.gitignore` ignores (build output such as `frontend/.dist_root/`,
`frontend/junit.xml`, `backend/.coverage`) and counts them in the evidence's
`ignored_untracked_excluded`. Tracked files, and untracked files that are not
ignored, are still reported, as are files hidden only by `.git/info/exclude`, a
personal excludes file, an untracked `.gitignore` or an uncommitted
`.gitignore` edit. Without `.git` (a `git archive` export) every file counts. Regenerate and verify `sbom/dev/` **after** the
manifest and pin are final, preserving its existing creation timestamp. Neither
this source-only preflight nor the targeted subset replaces fresh native CI.

### 4. Close the Bead

```bash
bd close <id>
```

### 5. Update README.md and CHANGELOG.md if Needed

If the change adds, removes, or modifies a feature, update the documentation.

Every user-facing change must also be recorded in [`CHANGELOG.md`](../CHANGELOG.md) under the `[Unreleased]` section, in the appropriate Keep-a-Changelog category (Added / Changed / Deprecated / Removed / Fixed / Security). When cutting a release, rename the `[Unreleased]` heading to the new version with the release date and start a fresh empty `[Unreleased]` section above it.

### 6. Commit and Open the PR

`dev` branch protection requires PRs with 4 passing status checks (`enforce_admins=true`: no one bypasses, including the PO). Direct push to `dev` is rejected. Branch from current `origin/dev`, push the branch, open a PR, wait for the required checks, then merge.

Each of those 4 names is emitted by exactly one job, on every PR. If you ever see the same context reported twice on one commit, stop: that is bead `enhancedchannelmanager-5rwzy` recurring, and a permanently green duplicate can hide a real failure behind the aggregate view. See `docs/testing.md` section "One source of truth per required check".

```bash
# Branch from current origin/dev
git fetch origin
git checkout -b <feature-or-chore-branch> origin/dev

# Stage and commit only changed files.
#   Stage the files this change actually touched, whatever they are.
git add <the files you changed>
#   CODE CHANGE ONLY: add the three version touchpoints bumped in step 3b.
#   An inert or docs-only change bumped nothing, so it stages nothing here;
#   adding these paths with no bump in them stages an empty change and the
#   commit fails.
git add frontend/package.json backend/main.py backend/routers/backup.py
git commit -m "v0.x.x-xxxx: Brief description"
#   Documentation-only commits carry no version, so their subject names the
#   change instead: `docs: brief description`.
```

#### 6a. Confirm the bump decision, before opening the PR

This is the **only** place the classifier has real input: the branch exists and the change is committed, so `origin/dev...HEAD` is exactly the file set the pull request will contain. Step 3a decided from the rule; this proves it.

```bash
git fetch origin
git diff --name-only --no-renames -z origin/dev...HEAD | python3 scripts/classify_changed_paths.py --input-format nul
```

The classifier prints four verdicts. For the bump decision, read `code_paths_changed` and `docs_paths_changed` together (`docs_site_affected` and `browser_specs_affected` only decide whether the docs site rebuilds and whether the backend-free browser specs run):

| Verdict | What it means |
| --- | --- |
| `code_paths_changed=false`, `docs_paths_changed=false` | Inert machine state. No bump was needed and none is present. Go on to `gh pr create`. |
| `code_paths_changed=false`, `docs_paths_changed=true` | Docs-only lane. No bump, seal record or SBOM was needed. If you bumped anyway, the touchpoints make the change code: drop the bump, amend, and re-run. Go on to `gh pr create`. |
| `code_paths_changed=true` | This change needs a bump. If step 3b was skipped, go back and do it now: bump the three touchpoints, `git add` them, `git commit --amend --no-edit`, and re-run the command above. |

The stderr line names every path that forced the code verdict. If it names a doc you expected to be allowlisted, read the allowlist table in 3a before arguing with it: each exclusion is there because a build, a seal, a test fixture or the site build executes or inventories that file.

**What CI runs on a docs-only pull request.** Every required check still reports, exactly once. `Backend Tests` runs every test marked `docs_content` (each backend test that reads an allowlisted path) instead of the full suite. `Docs Link Check` runs `mkdocs build --strict`; it stays advisory, as for every other change. `Frontend Tests`, `MCP Server Tests` and both `CodeQL Analysis` checks pass without running, because no file they analyse changed and none of their tests reads an allowlisted doc. No image is built. `backend/tests/_docs_lane_guard.py` fails, in every full backend run, any test that reads an allowlisted doc without the `docs_content` marker; add the marker when it does.

**After a docs-only merge, no image is published.** The dev Tests run skips `Publish Verified Dev Images`, because no image was built and the version did not change, and `:dev` keeps the image of the last code merge. Two consequences:

- `scripts/check_publish.py` on the docs-only merge commit reports that no publish job ran for it. That is expected; run it with `--commit <the last code merge>` instead to confirm `:dev` is current.
- A docs-only merge may land while an earlier code merge's publication is still being authorized. That code merge still publishes: on `dev`, authorization accepts a candidate whose every newer commit is docs-only (bead `enhancedchannelmanager-fapr2`; see "Check publish evidence and current tag markers" below). No merge ordering is needed. `:dev` then carries the code merge's image, and its `GIT_COMMIT` marker and `dev-<short sha>` tag name the code merge, not `dev`'s head; that is correct, because none of the docs-only files is in the image.

`--no-renames` is not optional here. Without it `git diff --name-only` prints only the *destination* of a rename, so moving a source file to a `.md` path presents a changed-file set that is entirely Markdown. It is the same flag the `detect` jobs in `test.yml` and `build.yml` use, for the same reason.

```bash
# Push and open the PR
git push -u origin <feature-or-chore-branch>
gh pr create --base dev --head <feature-or-chore-branch> \
  --title "v0.x.x-xxxx: Brief description" \
  --body "Summary of the change and link to the bead."

# Run `gh pr create` from the checkout being shipped. Remove any branch
# worktree and check the branch out in the main checkout before opening its
# PR. (The local `version-advance-guard` PreToolUse hook that used to police
# this step was removed with the CI gate reduction.)

# Wait for the 4 required checks AND for the PR to be mergeable.
# Do NOT use `gh pr checks <#> --watch` here: see "Read the gate, not just
# the checks" below for why an all-green watch can still be unmergeable.
gh pr view <#> --json statusCheckRollup,mergeable,mergeStateStatus --jq '
  ((.statusCheckRollup // [])[]
    | select((.name // .context) as $n
        | ["Backend Tests","Frontend Tests",
           "CodeQL Analysis (python)","CodeQL Analysis (javascript-typescript)"]
        | index($n))
    | "  \(.name // .context): \(.conclusion // .state // "PENDING")"),
  "  mergeable=\(.mergeable)  mergeStateStatus=\(.mergeStateStatus)"'

# Merge with a merge commit (NOT --squash, NOT --rebase) per ADR-004 —
# preserves per-commit bisection/forensics into dev.
gh pr merge <#> --merge --delete-branch

# Verify
git checkout dev && git pull
git status  # MUST show "up to date with origin"

# Check publish evidence and current tag markers (see below; this is NOT optional)
.venv/bin/python scripts/check_publish.py
```

The required check names above are pulled from `gh api /repos/MotWakorb/enhancedchannelmanager/branches/dev/protection | jq '.required_status_checks.contexts'`. If branch protection changes, update this list.

#### Read the gate, not just the checks

`gh pr checks <#> --watch` reports **check conclusions and nothing else**. It has no view of whether the branch actually merges, so a PR whose four required checks are all green can still be sitting on a merge conflict, and the watch will report green right up to the moment `gh pr merge` refuses. That blind spot nearly landed a conflicted merge on 2026-08-10.

Re-run the `gh pr view` command above until all three conditions hold:

1. **Four context lines appear.** Exactly four, one per required name. A name that never appears is worse than a failing one: branch protection waits forever for a context no job emits, and `enforce_admins=true` means nobody can bypass it. If a required name is missing, stop and fix the workflow that should emit it, rather than waiting.
2. **Every one reads `SUCCESS`.** `PENDING`, `QUEUED` or `IN_PROGRESS` means keep polling. `FAILURE` means fix the branch. `SKIPPED` on a required context is a red flag, not a pass: GitHub counts a skipped job as satisfying the check, so a `SKIPPED` required context means a job skipped itself instead of gating its steps.
3. **`mergeStateStatus` is `CLEAN`, or is `UNSTABLE` and you have read the failing non-required check and decided to accept it.** See "When `UNSTABLE` is the terminal state" below: `UNSTABLE` can be permanent, and the ship agent is required to drive the merge, so it needs a documented exit rather than a poll that never ends.

| `mergeStateStatus` | What it means | What to do |
| --- | --- | --- |
| `CLEAN` | Required checks green, no conflict. | Merge. |
| `UNSTABLE` | A non-required check is failing; the required four are green. | Read the failing check, then decide. |
| `BLOCKED` | A required check is failing, missing, or a review is outstanding. | Do not merge. Find which one. |
| `DIRTY` | Merge conflict with the base branch. | `git fetch origin && git merge origin/dev`, resolve, push. |
| `BEHIND` | The branch is behind the base and the base requires up-to-date branches. | Update the branch from `origin/dev`. |
| `UNKNOWN` | GitHub has not finished computing mergeability. | Poll again; it resolves within seconds. |

`mergeable` carries the same signal in coarser form (`MERGEABLE` / `CONFLICTING` / `UNKNOWN`). It is worth printing alongside `mergeStateStatus` because it settles first after a push, so it is the earlier warning of a conflict.

##### When `UNSTABLE` is the terminal state

`UNSTABLE` means every required check is green and something else is red. Polling will not clear it. After the CI gate reduction only one job on a PR is a non-required context: `MCP Server Tests`, which is kept for the sidecar coverage it provides rather than as a gate. It failing produces a permanent `UNSTABLE`.

`CLAUDE.md` requires the ship agent to drive the merge, so "wait for `CLEAN`" is not a usable instruction here. The rule is:

- **Open the failing job and read it.** `gh pr checks <#>` lists the non-required failures by name.
- **If the failure is caused by this branch, fix it and push.** A broken link, a new em-dash, a fake-test marker: these are your change's defects even though branch protection will not stop you.
- **If it is a known flake or unrelated infrastructure failure, merging on `UNSTABLE` is allowed.** Say in the merge message which check was red and why you accepted it.
- **Never merge on `UNSTABLE` without naming the red check.** The whole point of these jobs being unrequired is that a human or agent judges them; skipping the judgement makes them decorative.

#### What a green check actually ran

All four required checks gate their real work on `scripts/classify_changed_paths.py`. Approved root machine-generated `.beads` state runs no test suite, but it is not a no-op: `Backend Tests` still checks out the repository, sets up Python and runs the repository-wide secret scan (`scripts/secret_scan.py`), and fails on a finding. A docs-only change (step 3a's allowlist) runs only the doc-content tests and the secret scan in `Backend Tests` and the strict site build in `Docs Link Check`. Every other path runs the suites, and the secret scan. The check name is identical in all three cases, so every required job writes one line to the run's **Summary** page saying which happened.

Read that summary before treating a green rollup as proof the suite passed. `gh run view <run-id>` links it, or open the run in the browser.

#### Watching a run without exhausting the API quota

Every monitor on this machine draws on one authenticated REST quota of 5000
requests an hour. `gh run watch` polls every 3 seconds by default, about 1200
requests an hour each, so a few monitors left running can spend the whole
quota. On 2026-11-08 they were running when it ran out: the monitors exited
with HTTP 403, which read like a failed workflow while every job had passed
(bead `enhancedchannelmanager-r7dww`). The rules:

- **One monitor per run.** Whoever owns the merge owns its monitor; nobody
  else starts a second one for the same run.
- **Poll at 60 seconds or longer, never under 15, with a request budget and a
  deadline.** A 60-second poll costs 60 requests an hour, about 1% of the
  quota. A dev Build has taken up to 76 minutes and the publication wait has
  a 120-minute ceiling, so 150 minutes covers a full dev cycle.
- **Back off from the polled endpoint's own headers.** Honour `Retry-After`
  first, then wait for `x-ratelimit-reset` when `x-ratelimit-remaining` is 0.
  Do not consult `/rate_limit` to decide: during the incident it reported
  4185 remaining while the run endpoint returned 0. Never retry a refusal at
  once, and never switch to another credential to get around it.
- **A monitor error is not a job failure.** A 403, a 404, a timeout or an
  exhausted budget means the monitor could not read the run. It says nothing
  about the run's result. Read the run again before acting, and never rerun a
  workflow or waive a gate because a monitor died.
- **Exact-head verification still applies.** A finished monitor does not
  replace the merge gate above or the publish check below.

`scripts/gh_watch_budget.py` follows all of these rules. It costs one request
per poll:

```bash
.venv/bin/python scripts/gh_watch_budget.py --repo MotWakorb/enhancedchannelmanager \
  <run-id> --expect-sha <merge-sha>
```

| Exit | Meaning |
| --- | --- |
| `0` | The run completed with conclusion `success`. |
| `1` | The run completed with any other conclusion, a real failure. Open it. |
| `2` | Bad arguments, for example `--interval` under 15. |
| `3` | Monitor error, not a run failure: budget or deadline spent, still rate limited when the deadline arrives, HTTP 4xx, repeated read failures, or a run for another commit. |

The defaults are `--interval 60`, `--max-requests 150`,
`--deadline-minutes 150` and `--reserve 100`. When remaining quota falls to
the reserve or below, the helper waits for the reset rather than spend the
last of a quota other tools share.

#### Check publish evidence and current tag markers

A merged PR is not a published image. Merging to `dev` triggers independent
**Tests** and **Build and Push Docker Image** verification workflows. Image
builds and scans no longer wait on a polling job: a wedged test runner cannot
hide image-build evidence. After its required test jobs succeed, the **Tests**
workflow calls `publish-images.yml` as the reusable **Publish Verified Dev
Images** job. That called workflow publishes only when the exact-SHA build
evidence is successful and the SHA is still current on `dev`: `dev`'s head, or
an ancestor of it whose every newer change is docs-only (below). Standalone
**Publish Verified Images** runs still appear on the dev path, triggered when
Tests or Build completes; they publish nothing and skip at **Authorize
Exact-SHA Publication**. Each skipped run gets a concurrency group of its own,
so it cannot cancel the reusable publisher. Standalone `workflow_run` runs
execute the default branch's copy of `publish-images.yml`, which may key its
group on the branch name, so the reusable dev lane is named
`publish-images-dev:reusable`: `:` is not allowed in git ref names, so no
branch-derived group can match it (bead
`enhancedchannelmanager-9iagf`). Until publication succeeds, mutable tags
retain their last known-good image.

**Authorize Exact-SHA Publication** waits until the exact SHA's Tests and
Build runs reach a terminal state, up to a 120-minute ceiling (job timeout
135 minutes). It replaced a fixed 30-minute poll that dev Builds (median 59,
maximum 76 minutes) regularly outlasted (bead `enhancedchannelmanager-xw7xh`).
The wait stays fail-closed: a Build or Tests run that ends in anything but
`success` refuses at once, as do a missing Build run and mismatched evidence.

A `dev` head that has moved past the candidate decides by what moved it (bead
`enhancedchannelmanager-fapr2`). The step asks GitHub's compare API for the
candidate against the new head, and `scripts/image_publish_policy.py
docs-only-successor` accepts it only when all of these hold: the candidate is
a strict ancestor of the head (status `ahead`, `behind_by` 0, the candidate
as merge base), the commit list is complete and contains the head, the
changed-file list is below the API's 300-file cap, and
`scripts/classify_changed_paths.py` itself reports `code_paths_changed=false`
for every changed file and rename source. The candidate then stays current
and publishes, with a `Publishing past documentation-only commits` notice;
the publish decision re-judges the same compare evidence. The image, its tags
and labels, and its attestation are the candidate's. This applies on `dev`
only: `main` still publishes only its exact head, because its tags name
releases and releases are cut one at a time. The head is judged before the
wait, on every poll, and once more after the decision, and a head the check
does not accept at any of those points ends publication.

Any other moved head does not publish, but it is not a failure either: the
newer commit carries code, and its own run publishes. Any doubt the policy
raises about a compare answer it could read (an error payload, an incomplete
answer, the 300-file cap) is treated the same way, deliberately: when such a
doubt hits a head that really is docs-only, nothing publishes the candidate
until the next code merge, and `check_publish.py --commit <the code merge>`
reports the lag. A compare that cannot be fetched or parsed at all (3 failed
tries, or output that is not one JSON array of pages) is different: it fails
the run with an `::error::` naming a compare API failure, at whichever check
it happens, because the head may well be docs-only and a docs-only merge never
runs the publisher (bead `enhancedchannelmanager-748v0`). Rerun the failed
run; the compare for two fixed SHAs is safe to ask again. A stale skip then
ends green with a `Publication skipped: stale candidate` notice ("Candidate X
is stale; refs/heads/dev is Y") and output `publishable=false`, and the
**Publish Images** and manifest jobs skip, because they run only on
`publishable == 'true'` (bead `enhancedchannelmanager-wf6dq.32`). After a refusal for a failed Build, rerun the
Build first, then `gh run rerun <tests-run-id> --failed` once it is green,
**but only while that SHA is still `dev`'s head** (`git ls-remote origin
refs/heads/dev`). Rerunning Tests for a superseded SHA re-enters the
`publish-images-dev:reusable` lane and, through `cancel-in-progress`, cancels
the current head's in-flight authorization. The stale rerun then skips as
stale, so neither SHA publishes. Only this repository's `push` runs on the branch
count as the latest Tests or Build run, so a fork PR's run of the same commit
cannot block publication. Read-only API calls inside the wait are retried 3
times, and a persistent error still refuses.
The `dev` path is a reusable call, so it runs `dev`'s copy of the file and
this applies as soon as it merges. The `main` path is a `workflow_run`, which
runs the default branch's copy, so it applies there only after a release cut.

**Known transient failures are rerun once automatically.** The last job of
Build and of Tests, **Request Transient Rerun Evaluation**, dispatches
`.github/workflows/ci-transient-rerun.yml` (dev's copy) with the run's id.
That workflow reruns the failed jobs with `gh run rerun --failed` once, and
only when `scripts/ci_transient_rerun.py` finds every failed job's log
transient: a dropped TLS connection, `[Errno 101] Network unreachable`, an
evicted buildx or Actions cache entry, a missing Trivy release, a busybox.net
timeout on the last retry, a GHCR `writing blob: ... EOF`, a `mirror.gcr.io`
request-quota error, Docker Hub rejecting the runner's login, or a publication
refused because Build had failed. A test, coverage or hash-mismatch failure
anywhere in the log vetoes it. The manual recovery above is what it automates,
under the same rules: Tests is rerun only after the commit's Build has
succeeded, never for a commit that is no longer the branch head, never for a
fork, and never past attempt 1. A job that hits its `timeout-minutes` is
cancelled, not failed, so it is never rerun: a rerun would meet the same
limit. GitHub marks such a job grey with "The job has exceeded the maximum
execution time", and its `always()` steps still upload the evidence; on
**Stable Alpine Native Python Acceptance** the backend gate's own result is
in `backend-gate.log` in the `alpine-python-native-<arch>-<sha>` artifact.
That job's limit is 180 minutes (bead `enhancedchannelmanager-khe2e`).
Each evaluation's verdict and reason are on
the **CI Transient Rerun** run's Summary page. A failure it declines, or a
rerun that fails again, still needs a person. The request job is advisory: it
cannot turn a green run red. **It is not active yet:** GitHub dispatches a
workflow only when its file exists on the default branch, `main`, and
`ci-transient-rerun.yml` reaches `main` with the next release cut. Until then
the request job logs `workflow ci-transient-rerun.yml not found on the default
branch` as a warning, nothing is rerun, and every transient failure needs the
manual rerun above.

The published `:dev` tag has silently lagged `dev` four times, from four unrelated causes:

1. A Buildx flake that skipped the multi-arch manifest.
2. A GitHub Actions outage that orphaned queued runs.
3. A frontend test flake that correctly gated the publish.
4. PR #793 (2026-08-07): the `dev` Tests workflow failed on one order-dependent frontend flake, so the publish gate correctly refused to ship from a failed suite.

In every case the gate behaved correctly and nothing surfaced the drift. On the most recent one, `dev` carried the fix and the registry did not, for about five hours, until an unrelated merge republished it by accident. Nobody noticed until somebody went looking.

So after `git checkout dev && git pull`, run:

```bash
.venv/bin/python scripts/check_publish.py
```

The script checks two things for the merge commit at `HEAD`:

1. The exact SHA's **Tests** push run concluded `success`, and its final reusable **Publish Verified Dev Images / Publish Verified Multi-Arch Manifests** job concluded `success` on that exact run attempt. An overall green Tests run without exactly one such job is not publish-job evidence.
2. The manifest contains exactly `linux/amd64` and `linux/arm64`, with neither a missing, duplicate, malformed, nor unexpected platform. Each config carries exactly one `ECM_VERSION` and one full 40-character `GIT_COMMIT`; both platforms agree, the version equals `frontend/package.json` **at that commit**, and the commit marker equals the resolved SHA. Missing, duplicate, malformed, conflicting, or stale markers fail the check.

Both must hold. The script reports the exact workflow attempt/job outcome and current mutable-tag marker values as separate evidence. This point-in-time check trusts actors allowed to write the tag; it does not cryptographically bind image bytes to that workflow job.

**It is a post-merge check, deliberately not a CI gate.** A check that runs after the merge cannot gate the merge it follows, and adding it to the PR flow would put a permanently-failing context on every open PR. Running it *before* the merge is the one way to misread it: on a feature branch the version bump has not reached `dev` yet, so the registry cannot possibly carry it. The script detects that case and prints a `PRE-MERGE RUN` banner saying the mismatch is expected.

If it fails after a merge, re-run the failed workflow from the URL the script prints. Do not wait for the next merge to republish by accident.

```bash
gh run rerun <run-id> --failed
```

Useful flags:

| Flag | Effect |
| --- | --- |
| `--commit <sha>` | Verify a specific commit instead of `HEAD`. |
| `--pull` | After mandatory inspection of exactly `linux/amd64` and `linux/arm64`, drop and re-pull the tag and require the host image's `ECM_VERSION` and full `GIT_COMMIT` to match those manifest markers. A successful pull cannot rescue failed manifest inspection. |
| `--skip-workflow` / `--skip-image` | Run only one of the two checks. The flags cannot be combined because that would check nothing. With `--skip-image`, `--pull` has no image operation to perform. |

The default check requires the ECM platform contract: exactly `linux/amd64` and `linux/arm64`, each carrying one copy of both markers. The additive `--pull` check confirms that a fresh host pull resolves to the same marker values. Image history/digest lookup remains a fallback for historical images that predate these markers.

#### Where CI pulls Docker Hub images from

CI image jobs fetch Docker Hub images (the BuildKit daemon, and the `python` and `node` base images that Dockerfiles name) through Google's Docker Hub mirror, `mirror.gcr.io`, not from Docker Hub directly. GitHub-hosted runners come with a Docker Hub login already configured. Since 2026-12-16, Docker Hub has rejected that login ("unauthorized: incorrect username or password", actions/runner-images#15549), and every image job then failed while starting BuildKit.

- **BuildKit daemon:** each `docker/setup-buildx-action` step starts `mirror.gcr.io/moby/buildkit:<version>@sha256:<digest>`.
- **Base images:** the same step gives BuildKit a registry mirror for `docker.io`, through `buildkitd-config-inline`. Dockerfiles, `FROM` lines, SBOMs and provenance still name `docker.io` images, but BuildKit downloads them from the mirror.
- **No fallback once a download starts:** BuildKit can try Docker Hub instead of the mirror only while it looks an image up, and that fails too while the runner's Docker Hub login is broken. Once the image is found, its layers come from the mirror alone. A mirror error during a layer download fails the build: CI has seen `429 Too Many Requests` / `Quota exceeded for quota metric ... artifactregistry.googleapis.com` on a base-image layer end the job with no retry from Docker Hub. The BuildKit daemon image itself names `mirror.gcr.io` directly, so its pull has no fallback at all.
- **Content cannot change:** every Docker Hub image CI uses is pinned to a `sha256` digest, so the mirror and Docker Hub can only serve the same bytes. The mirror changes where an image is downloaded from, not what is built.
- **Nothing else pulls:** no workflow runs `docker pull`, uses service containers or job containers, and every `docker run` passes `--pull never`. The runner's own Docker daemon therefore needs no mirror.

**When the mirror hits its quota, rerun.** Google limits how many requests `mirror.gcr.io` accepts per minute, and a busy CI run can go over it. The failed job then shows `429 Too Many Requests` or `Quota exceeded for quota metric ... of service 'artifactregistry.googleapis.com'`. The policy is to keep the mirror and rerun the failed jobs (`gh run rerun <run-id> --failed`, or **Re-run failed jobs** in the Actions UI), not to copy the images to another registry. `scripts/ci_transient_rerun.py` classifies these quota errors, and Docker Hub's rejection of the runner's login, as transient, so a failed **Build** or **Tests** run gets its one automatic rerun for them. That automatic rerun takes effect only once `.github/workflows/ci-transient-rerun.yml` reaches `main` (see "Known transient failures are rerun once automatically" above); until then, and for any other workflow that builds images, such as **Stable Alpine Native Python Acceptance**, rerun by hand.

`backend/tests/unit/test_buildkit_daemon_pin.py` and `backend/tests/unit/test_ci_registry_mirror.py` fail if a `setup-buildx-action` step loses the mirror or the pinned daemon image, if a Dockerfile that CI builds names an unpinned base image, or if a workflow pulls through the runner's daemon. To go back to pulling from Docker Hub directly, change the `driver-opts` image, drop `buildkitd-config-inline`, and update both tests in the same change.

### 7. File Beads for Remaining Work

Create beads for anything that needs follow-up.

### Worktree quirks: npm and node_modules unavailable

When an agent is spawned into `.claude/worktrees/agent-*/`, the git sparse-checkout
does not carry `frontend/node_modules`, and the agent's shell environment does not
have `fnm`/`nvm` on `PATH`. Running `npm run lint`, `npm test`, or `npm run build`
fails immediately with "command not found".

**Root cause:** git worktrees share the `.git` object store but each has its own
working tree populated by the sparse-checkout filter. `node_modules` is gitignored
and therefore absent in every fresh worktree. The agent harness does not run
`npm install` on spawn, and the subagent shell does not inherit the parent session's
`fnm`/`nvm` init.

**Why a plain symlink is not enough:** the main checkout's `node_modules` is installed
inside the container as root, so `node_modules/.vite-temp` and `node_modules/.vite`
are owned by root:root (0755). Vite's config-loader writes per-run `.mjs` timestamp
files into `.vite-temp`; the dep-optimizer writes its cache into `.vite`. Both
EACCES immediately in a non-root worktree even though a `mkdir(.vite-temp, {recursive:true})`
returns success (the dir already exists).

**Fix:** run the bootstrap script once from the worktree root:

```bash
bash scripts/worktree-bootstrap.sh
```

The script creates a **real, writable `frontend/node_modules` directory** in the
worktree (replacing any old plain symlink). Inside it, `.vite-temp/` and `.vite/`
are local writable directories owned by the agent user. Every package and `.bin` is
symlinked from the main checkout's `node_modules` so no disk duplication occurs.

After bootstrapping, invoke frontend tooling via the `.bin` wrappers directly instead
of `npm run`:

```bash
./frontend/node_modules/.bin/vitest run
./frontend/node_modules/.bin/eslint frontend/src --max-warnings 0
./frontend/node_modules/.bin/tsc --noEmit
./frontend/node_modules/.bin/vite build
```

You also need `node` on `PATH`. The correct fnm path on this system is:

```bash
export PATH="$HOME/.local/share/fnm/node-versions/v22.22.2/installation/bin:./frontend/node_modules/.bin:$PATH"
```

Note: the fnm root is `$HOME/.local/share/fnm/` (NOT `$HOME/.fnm/`, which does
not exist on this host). The `fnm` binary itself lives at
`$HOME/.local/share/fnm/fnm`; node versions are under
`$HOME/.local/share/fnm/node-versions/`.

See `frontend/CLAUDE.md` → "Worktree workaround" for a quick-reference version of
these steps.

### Worktree quirks: harness-level caveats (not fixable in this repo)

These two behaviors are Claude Code harness behaviors. They cannot be fixed by
in-repo changes; document them here so agents know the mitigations.

**cwd-trap:** The Bash tool's working directory resets to the **main checkout** root
between tool calls, not to the worktree root. A stale `cd <worktree>` from a prior
turn does not persist. Mitigation: always use **absolute paths** for every Read,
Edit, and Bash call. Use `pwd && git branch --show-current` to verify context before
any destructive git operation.

**Locked-worktree accumulation:** Terminated or crashed agents sometimes leave their
worktree directories with a lock file, preventing `git worktree remove`. To clear:

```bash
# List all worktrees
git worktree list

# Force-remove a stale worktree (safe when no uncommitted changes)
git worktree remove -f /path/to/.claude/worktrees/agent-<id>

# If the lock file blocks even --force, remove it manually first:
rm /path/to/.claude/worktrees/agent-<id>/.git/worktree-lock   # or similar path
git worktree prune
```

Skip any worktree that shows uncommitted changes in `git -C <path> status`. Those
may be in-flight agent work, not orphans.

## Critical Shipping Rules

- Work is NOT complete until the PR merges into `dev`
- NEVER stop before the PR is merged: an open PR is not a shipped change
- NEVER say "ready to merge when you are": YOU must drive the merge once the required checks are green
- If a required check fails, fix the underlying issue and push to the same branch; do not bypass or skip checks
- Always use `enhancedchannelmanager` as the repository name when creating beads
- **NEVER chain `bd create` and `bd close` in one command**: the `bd list` output format doesn't work with shell parsing. Always run them as separate commands:
  ```bash
  bd create enhancedchannelmanager "Description"  # Note the ID it prints
  bd close <id>                                    # Use the exact ID
  ```
- Do NOT run `bd sync` as part of code commits. `bd sync` is ONLY for syncing beads issue tracking data.

## MCP Release Verification

The MCP publication path is fail-closed for both AMD64 and ARM64. The
architecture-specific digest scans include operating-system and library
findings at Critical and High severity, whether or not an upstream fix is
available, and both must succeed before the multi-architecture manifest job
runs. There is no wildcard, waiver file, or `ignore-unfixed` bypass. A red MCP
image scan means the manifest must not be created; retain the last published
digest while the base image or dependency is remediated.

Before cutting any release that touches MCP code, the releaser must walk the manual verification checklist in [`docs/runbooks/mcp-release-verification.md`](runbooks/mcp-release-verification.md). This covers:

1. Static `Authorization: Bearer` connection end-to-end and query rejection
2. Making a tool call over the static-key connection
3. Settings panel smoke check (MCP server status, key generate/regenerate)

Sign-off text from the checklist goes in the release PR description alongside the G1a–G8 gate checklist.

> **Note (bd-9axgc):** the MCP OAuth "Custom Connector" offering was retired. The
> static Bearer-header path is the supported MCP authentication method. The OAuth
> verification steps were removed from this checklist.

Releases that do not touch `mcp-server/` or `MCPSettingsSection.tsx` may skip this checklist (at releaser discretion).

## Release Workflow (Merging to Main)

Release cuts are **intentional, gated acts**, not emergent side effects of whatever PR next targets `main`. This workflow is authoritative per [ADR-004: Release-Cut Promotion Discipline](adr/ADR-004-release-cut-promotion-discipline.md); read that ADR for full context on why each step exists and which alternatives were rejected.

**Who**: PO (authorizes the cut) + Project Engineer (executes the mechanics). **When**: on PO decision to promote a specific `dev` SHA to `main`. **Why this shape**: the short-lived `release/vX.Y.Z` branch creates an explicit cut point, the merge-commit PR preserves per-commit bisection/forensics into `main`, and the pre-cut gate (G1a–G8 below) closes the 0.16.0-rollback failure mode (shipped with open P0/P1 bugs) and the PR #82 failure mode (scope-sprawl doc PR swept 90 unrelated commits).

Non-release PRs to `main` are forbidden: documentation, dep bumps, config tweaks, and feature work all flow through `dev` and reach `main` only via the next release cut. The one exception is the hotfix path below.

### Cut Mechanics (Step-by-Step)

Adapted from ADR-004 §"Cut Mechanics", with the post-cut dev update (step 8) corrected for `dev` branch protection: the ADR's original `git push origin dev` is rejected by the required-status-check rule, so the back-merge + counter-reopen are delivered via a PR (bd-5s1vd). ADR-004's mechanics predate that protection and should get a matching addendum. Steps 0 and 5 are load-bearing discipline; steps 1–4 and 6–9 are mechanical.

```bash
# 0. Pre-flight — gate items G1a, G1b, G7 (human checks)
bd list --priority 0                              # G1a: every unresolved status must be empty
bd list --priority 1                              # G1a: every unresolved status must be empty (or justified)
gh api repos/:owner/:repo/code-scanning/alerts --paginate \
  | jq '[.[] | select(.state=="open" and (.rule.security_severity_level=="high" or .rule.security_severity_level=="critical"))] | length'
                                                   # G1b: must be 0 (or each formally waived)
gh pr list --base main --state open --json number,title
                                                   # G7: must be empty (or only a hotfix PR with priority)
python scripts/publish_board.py                    # G1a: publish the scrubbed board (see "Publishing the bead board")

# 1. Cut the release branch from the chosen dev SHA
git fetch origin
git checkout -b release/v0.17.0 <dev-cut-sha>

# 2. Bump version
# Edit frontend/package.json: "version": "0.17.0" (target release version per G6)
cd frontend && npm run build                      # validates the bump
cd ..

# 3. Promote CHANGELOG
# Edit CHANGELOG.md:
#   - Rename [Unreleased] heading to "[0.17.0] — 2026-MM-DD"
#   - Insert a fresh empty [Unreleased] section above it

# 4. Generate the release SBOM, then commit on the release branch
# Runs after the version bump: the SBOM directory is named for the release
# version and G8 fails if the two disagree. A release version (no -BUILD suffix)
# routes to sbom/vX.Y.Z/, which is a permanent record — never delete an older
# one. See sbom/README.md for the two-directory-kinds rule and for what these
# documents do and do not cover.
python scripts/generate_sbom.py generate --version 0.17.0
python scripts/generate_sbom.py verify --version 0.17.0   # what G8 will run in CI
git add frontend/package.json CHANGELOG.md sbom/v0.17.0
git commit -m "Release v0.17.0"
git push -u origin release/v0.17.0

# 5. Open the release-cut PR — capture the PR number for steps 6 & 7
# Replace the <paste ...> placeholder with the promoted CHANGELOG [0.17.0] block before running.
PR_URL=$(gh pr create --base main --head release/v0.17.0 \
  --title "Release v0.17.0" \
  --body "$(cat <<'EOF'
## Release v0.17.0

<paste the promoted CHANGELOG [0.17.0] block here>

### Pre-Cut Gate Checklist
- [ ] G1a: Zero unresolved P0/P1 bugs in the authoritative board (verified via `bd list`)
- [ ] G1b: Zero open HIGH/CRITICAL security findings not formally waived (GitHub Security tab)
- [x] G2: Backend Tests green (CI will verify)
- [x] G3: Frontend Tests green (CI will verify)
- [x] G4: CodeQL delta-zero vs. `main` (CI will verify via Code Scanning merge protection rule)
- [ ] G5: CHANGELOG [Unreleased] promoted to [0.17.0] with today's date, fresh empty [Unreleased] above
- [ ] G6: Version in frontend/package.json matches `0.17.0` (release branch name)
- [ ] G7: No other release-cut or hotfix PR targeting main is open
- [ ] G8: sbom/v0.17.0/ committed and regenerating it from this tree is a no-op
EOF
)")
PR_NUM="${PR_URL##*/}"                             # extract trailing number from gh pr create URL
echo "Release PR: $PR_URL (#$PR_NUM)"

# 6. Wait for CI green on all required checks, confirm all gate items, then merge
# --merge produces a merge commit (not --squash or --rebase); preserves per-commit bisection/forensics.
gh pr merge "$PR_NUM" --merge --delete-branch

# 7. Tag and release
# Use annotated tag (-a) so `git describe` and `git log --decorate` carry author/date metadata.
git checkout main && git pull
git tag -a v0.17.0 -m "Release v0.17.0"
git push origin v0.17.0
gh release create v0.17.0 --target main --title "v0.17.0" \
  --notes-file <(gh pr view "$PR_NUM" --json body -q .body)

# 8. Back-sync dev AND re-open the build counter — via a PR.
# `dev` is a protected branch: a direct `git push origin dev` is rejected with
# "GH006: Protected branch update failed ... N of N required status checks are expected".
# So the post-cut dev update is delivered as ONE dev-targeting PR that folds together
# the back-merge (CHANGELOG promotion + version, plus any stabilization fixes that landed
# on the release branch — all now on `main`) and the reopened build counter.
git checkout dev && git pull
git checkout -b chore/post-release-v0.17.0
git merge origin/main --no-edit          # fast-forwards to the released state (dev is an ancestor of main)
# Re-open the dev build counter: bump ALL THREE version touchpoints from "0.17.0"
# (no suffix, inherited from main) to the next build-numbered version "0.17.1-0000"
# (or the next planned minor's -0000). All three must agree; nothing checks
# this any more, so read them back by hand:
#   - frontend/package.json        "version"
#   - backend/main.py              FastAPI(version=...)
#   - backend/routers/backup.py    APP_VERSION
grep -m1 '"version"' frontend/package.json
grep -m1 'version=' backend/main.py
grep -m1 'APP_VERSION' backend/routers/backup.py
git add frontend/package.json backend/main.py backend/routers/backup.py
git commit -m "Post-release: back-sync dev + reopen build counter to 0.17.1-0000"
git push -u origin chore/post-release-v0.17.0
POST_PR_URL=$(gh pr create --base dev --head chore/post-release-v0.17.0 \
  --title "Post-release: back-sync dev + reopen counter (0.17.1-0000)" \
  --body "Back-syncs \`dev\` after the v0.17.0 cut (CHANGELOG already promoted on main) and reopens the build counter to 0.17.1-0000. Delivered via PR because \`dev\` is protected.")
# Wait for the required checks to pass, then merge (merge commit, per ADR-004):
gh pr merge "${POST_PR_URL##*/}" --merge --delete-branch

# 9. Delete the release branch — already done by `--delete-branch` in step 6 (both local
# and remote). Verify nothing lingers, then return the root checkout to dev:
git branch -a | grep "release/v0.17.0" || echo "release branch fully removed"
git checkout dev && git pull
```

**Root checkout MUST stay on `dev`** throughout. Never leave it on `main`.

### Pre-Cut Gate Checklist

All eight items must pass before the release-cut PR can merge. Copy-paste this block into the release-cut PR description (step 5 above already includes it). **Phase 2 (`bd-3d0tv`) lifted G1a, G1b, G5, G6, G7 to mechanical CI enforcement**, and `enhancedchannelmanager-3t0ht` added G8, via `.github/workflows/release-cut-gate.yml`. The workflow runs on every PR opened against `main`; exact matching release and hotfix title/branch pairs are the only admitted shapes, and every other main-bound PR fails closed. The PR-description checklist is now a redundant safety net (kept for the cut-authorizer to read; no longer the primary gate). G2, G3, G4 are mechanically enforced via existing required checks (`Backend Tests`, `Frontend Tests`, `CodeQL Analysis (python|javascript-typescript)`).

| # | Gate | Enforcement | Cites |
|---|---|---|---|
| G1a | **Zero unresolved P0/P1 bugs in the current authoritative board** (all scopes and every unresolved status), **and that board is no older than the cut** | Mechanical: `Release Cut Gate` reads the export on the dedicated remote `beads` branch and `scripts/release_gate_policy.py` includes `open`, `in_progress`, `blocked`, and `deferred`. Missing, empty, malformed, or unknown-status input fails closed. A second step (`check-board-freshness`) fails unless the `beads` tip carries exactly one `Exported-From-Dev: <sha>` trailer and was committed at or after the dev commit being cut (the merge-base of the PR head with `origin/dev`). PR-description justification remains reviewer-authorized. | `bd-vgm4l`; `bd-3d0tv`; `enhancedchannelmanager-04c0u.11`; `enhancedchannelmanager-103my` |
| G1b | **Zero open HIGH/CRITICAL security findings not formally waived** (GitHub Security tab + active advisories). This is distinct from G1a, so a mis-triaged finding cannot slip through "the bug board is clean" | Mechanical: `Release Cut Gate` workflow queries `code-scanning/alerts?state=open` and fails on any HIGH/CRITICAL. Dismissed-in-Security-tab alerts have `state=dismissed` and naturally pass. PR-description cross-reference (the second half of "formally waived" semantics) is human-verified | Complement to ADR-005 gate G4; `bd-3d0tv` automation |
| G2 | `Backend Tests` green on the release branch | Branch protection required check | Existing `bd-8w33i` |
| G3 | `Frontend Tests` green on the release branch | Branch protection required check | Existing `bd-8w33i` |
| G4 | **CodeQL delta-zero vs. `main` base** (both matrix check-runs). The delta is computed between the release-cut PR head and `main`, **not** against the release-branch cut SHA. The release branch's own base is transparent to GitHub's merge protection rule, which compares the incoming head to the target branch. | Code Scanning merge protection rule + branch protection required checks | ADR-005 |
| G5 | `CHANGELOG.md` `[Unreleased]` has been promoted to `[X.Y.Z]` with today's date and a fresh empty `[Unreleased]` above | Mechanical: `Release Cut Gate` workflow asserts (a) `[Unreleased]` heading present, (b) `[X.Y.Z] — YYYY-MM-DD` heading present with today's UTC date, (c) `[Unreleased]` line-number is above `[X.Y.Z]` (Keep-a-Changelog ordering) | `shipping.md` §CHANGELOG convention; `bd-3d0tv` automation |
| G6 | Version updated in `frontend/package.json` from the current `0.A.B-NNNN` dev build to the target release version `X.Y.Z`. The target is not necessarily `A.B` with the suffix stripped: a minor or patch bump is permitted (e.g., current dev tip `0.16.0-0041` → release `0.17.0`), but it must match the release-branch name (`release/vX.Y.Z`) | Mechanical: `Release Cut Gate` workflow extracts version from branch name and asserts `jq -r .version frontend/package.json` returns the same string | `shipping.md` §Increment the Version; `bd-3d0tv` automation |
| G7 | **No other release-cut or hotfix PR targeting `main` is open at merge time.** If a hotfix PR and a release-cut PR contend simultaneously, the **hotfix has priority**: the release-cut PR rebases on the merged hotfix and re-runs the gate. Prevents live-lock during an incident. | Mechanical at PR-open/sync (steady-state catch): `Release Cut Gate` workflow lists open PRs against `main` and fails on any other release/hotfix branch. The merge-time race window between the last sync and the merge click is still author/reviewer-verified | PR #82 root cause; `bd-3d0tv` automation |
| G8 | **`sbom/vX.Y.Z/` is committed and describes this tree.** Two SPDX 2.3 documents (`ecm`, `mcp`) plus an index recording the SHA-256 of every manifest they were derived from | Mechanical: `Release Cut Gate` runs `scripts/generate_sbom.py verify --version X.Y.Z`, which regenerates both documents from the release branch and byte-compares. A dependency bumped without regenerating, a hand-edited document, a deleted document, an extra file, and a wrong-version directory each fail; every one is red-proven in `backend/tests/unit/test_generate_sbom.py` | `sbom/README.md`; bead `enhancedchannelmanager-3t0ht` |

#### Publishing the bead board

G1a reads `.beads/issues.jsonl` from the remote `beads` branch, and nothing else
writes that branch: `bd sync` is gone. Publish it with `scripts/publish_board.py`
before every cut (step 0), after the dev commit you are cutting has merged. The
branch is public and permanent, so the script refuses to publish anything a scan
objects to:

1. It fetches `origin/dev` and `origin/beads`, then runs `bd export`.
2. **Deny-list scan.** Every value in the deny-list is matched in the export
   case-insensitively as plaintext, and its SHA-256 is matched against every run
   of 8 or more hex digits, so a published fingerprint of a short secret is
   caught as well as the secret itself.
3. **detect-secrets 1.5.0**, exactly. A hit is refused unless
   `scripts/board_publish_allowlist.json` names the same bead, detector type and
   hashed secret, so a new hit always fails. Only add an entry after reading the
   hit and confirming it is a public placeholder or checksum already on the
   board; never allow-list a real credential, scrub the bead instead. Get a
   hit's `hashed_secret` by running detect-secrets on the export yourself; the
   script deliberately does not print it.
4. It commits only `.beads/issues.jsonl` on top of `origin/beads` with an
   `Exported-From-Dev: <full origin/dev sha>` trailer, pushes without force,
   re-fetches, and requires the remote blob to equal the export.
5. It runs `release_gate_policy.py check-board` on the published file.

Findings are reported as bead id, field and deny-list line number, never the
value. Scrub the named beads (`bd update`) and re-run. `--dry-run` does
everything except the push.

**Where the deny-list lives.** `~/.config/ecm/board-denylist` on the machine
that publishes, or the path in `ECM_BOARD_DENYLIST`. It holds one known real
identifier per line (provider usernames, hosts, passwords that have leaked or
could); `#` lines are comments. It must stay **outside the repository**:
committing it would publish the values it protects, and the script refuses a
deny-list inside the work tree. A missing or empty deny-list refuses the run.
Add to it whenever a real identifier is found anywhere it should not be.

**detect-secrets.** The script runs `<python> -m detect_secrets`, where
`<python>` is `--detect-secrets-python`, else `ECM_DETECT_SECRETS_PYTHON`, else
`~/.cache/ecm/detect-secrets-1.5.0/bin/python`. Pass
`--bootstrap-detect-secrets` once to create that venv. Any version other than
1.5.0 refuses the run, because the allow-list was reviewed against it.

**Freshness.** `Release Cut Gate` fails G1a when the `beads` tip has no single
`Exported-From-Dev` trailer, or was committed before the dev commit being cut.
That commit is the merge-base of the PR head with `origin/dev`: not the
release-prep commit (always made after the board is published) and not the PR
merge ref (whose time is the moment the check ran). If the gate reports a stale
board, republish and re-run the check.

#### G8 coverage — read this before quoting an SBOM to anyone

The committed documents are **source-manifest** SBOMs. They cover the Python and
npm dependency sets and name the base images by digest. They do **not** enumerate
the OS packages inside those base images, and they assert **no image digest**.

That is structural, not an oversight: `build.yml` triggers on `main` and `dev`,
so the images a release publishes are built by the push to `main` that the
release PR's merge commit creates — after the branch is frozen. That merge commit
has a different SHA from the release branch tip, and `Dockerfile` bakes
`GIT_COMMIT` into the ECM image as an `ENV`, so an image built on `release/**`
is guaranteed to carry a different digest from the one that ships. Committing a
document that named that digest would be an inventory of an artifact nobody ever
receives. `sbom/README.md` carries the full statement and points at the Trivy
image scans for the OS-layer question.

**G8 governs release records only.** `sbom/vX.Y.Z/` directories accumulate and
are kept forever — that history is what answers "which shipped versions contain
this package". `sbom/dev/` is a different animal: a single transient snapshot of
whatever `dev` carries, superseded rather than accumulated, and not an artifact
of record. The two are separated by path, not by convention, because the version
shape decides the path; a build-numbered version cannot produce a release
directory. Do not delete a `vX.Y.Z` directory, and do not add a second dev
snapshot. Refresh `sbom/dev/` in any PR that changes a dependency manifest or a
Dockerfile base image — the backend suite goes red if you forget.

#### `Release Cut Gate` workflow output

The workflow lives at `.github/workflows/release-cut-gate.yml`. To inspect its output for a given release PR, check the "Release Cut Gate" check on the PR's checks tab, or:

```bash
gh run list --workflow=release-cut-gate.yml --branch release/vX.Y.Z --limit 1
gh run view <run-id> --log
```

Per-gate pass/fail messages are prefixed with the gate name (`G1a PASS:`, `G5 FAIL: ...`) for grep-friendly inspection. Hotfixes use the documented carve-outs. Accidental feature, documentation, or malformed release PRs targeting `main` fail the policy classifier; editing a title or branch cannot turn an unrecognized main-bound PR into a green bypass.

#### G1b "formally waived" semantics

A HIGH/CRITICAL CodeQL or active security advisory finding is **formally waived** for purposes of G1b only when **both** of the following are true at merge time:

1. **GitHub Security-tab dismissal with rationale.** The alert is dismissed in the repository's Security tab via the GitHub UI, with a non-empty comment recording the dismissal category and a one-line justification. The dismissal becomes part of the alert's audit record and is visible to the monthly/quarterly dismissal-log audit. Permitted dismissal categories are exactly those defined in [ADR-005](adr/ADR-005-code-security-gating-strategy.md) §Dismiss-With-Comment Policy: **false-positive (with linked evidence)** or **test-only sink**. "Won't fix" is **not** a Phase 1 dismissal category. Risk acceptance for a confirmed true-positive runs through a separate Security-Engineer-reviewed bead, and the alert stays open (G1b is therefore **not** satisfied for that finding).
2. **PR-description cross-reference.** The release-cut PR description includes a line citing the alert number, the dismissal category, and the dismissing user, e.g. `- Alert #1418 (py/path-injection, HIGH): dismissed as false-positive (with evidence) on 2026-04-22 by @user — sanitized via Path.resolve().relative_to() at backup.py:164-167.` This belt-and-suspenders cross-reference makes the waiver legible to the cut-authorizing reviewer without requiring them to context-switch into the Security tab, and survives in `git log` after the dismissal record is later edited or the alert is reopened.

A Security-tab dismissal **without** a corresponding PR-description line does **not** satisfy G1b. The cross-reference is the visible-in-PR-record half of the gate. Conversely, a PR-description claim of dismissal **without** an actual Security-tab dismissal is a false attestation; reviewers must spot-check by running the G1b query in `Cut Mechanics` step 0 and confirming it returns `0` after the claimed dismissals.

This mirrors ADR-005's Dismiss-With-Comment Policy item 1 ("the comment becomes part of the alert record and is visible in future audits") and extends it to the release-cut surface so the same dismissal evidence is visible in two places: the Security tab (for security audits) and the PR description (for release-cut audits).

### Hotfix Path

Genuine production-blocking bugs, critical security advisories, and GHCR/branch-protection emergencies can bypass the release-branch mechanism via a **hotfix PR branched directly from `main`**, not from `dev`. Prose rules (per ADR-004 §4):

- **Branch name**: `hotfix/vX.Y.(Z+1)-description`: patch version increment by default. Minor bump permitted only with explicit PO authorization recorded in the hotfix PR description (e.g., schema change to mitigate a CVE).
- **Scope**: minimal. One bug or one advisory per hotfix; no opportunistic cleanup.
- **Gates that apply**:
  - G2, G3, G4 (tests + CodeQL): must pass as on any release cut. **Exception (G4 re-attribution waiver)**: if a security hotfix trips CodeQL delta-zero solely because its touched code is near a pre-existing `main` finding that CodeQL re-attributes to the new commit, the author may waive G4 with a linked Security-tab dismissal rationale in the PR description. Genuinely new HIGH/CRITICAL findings introduced by the hotfix code **cannot** be waived.
  - G1a applies only to bugs *regressed or introduced* by the hotfix. Pre-existing P0/P1s on `dev` are being bypassed intentionally because the hotfix is more urgent.
  - G1b applies only to findings *introduced* by the hotfix. The hotfix is often the remediation of a pre-existing finding and must not block itself.
  - G5 (CHANGELOG) applies with a hotfix-scoped entry.
  - G6 (version) applies as a patch bump.
  - G7 (no other main-bound PRs) applies; hotfix-has-priority tiebreaker.
- **Back-merge to `dev` within 24 hours**, manual, via a standard `dev`-targeting PR that merges the hotfix branch. Merge (not cherry-pick) preserves the hotfix commit chain in `dev`'s history and keeps bisection symmetric with the release-cut pattern.
- **Hotfixes should be rare.** Every hotfix is a signal the pre-cut gate failed. File a retro bead for each.
- **Mechanical ceiling**: if more than **two hotfixes** land between consecutive release cuts, a **mandatory incident review bead** must be filed and landed before the next release cut can proceed. This prevents the `hotfix/*` branch from becoming a de facto replacement for the release-cut PR (the PR #82 pattern with different branch names).

Step-by-step hotfix commands follow the same shell pattern as the release cut above, substituting `release/vX.Y.Z` with `hotfix/vX.Y.(Z+1)-description` and branching from `main` rather than a `dev` SHA. CHANGELOG entry goes under a hotfix-scoped version heading.

## Branch Protection on Main

`main` is protected (configured via bead `enhancedchannelmanager-8w33i`). Enforced rules:

- **Required status checks** (strict, branch must be up-to-date): `Backend Tests`, `Frontend Tests` (both in `.github/workflows/test.yml`), `CodeQL Analysis (python)` and `CodeQL Analysis (javascript-typescript)` (matrix in `.github/workflows/build.yml`), and `Release Cut Gate` (mechanical G1a/G1b/G5/G6/G7/G8 verification in `.github/workflows/release-cut-gate.yml` per `bd-3d0tv` and `enhancedchannelmanager-3t0ht`).
- **Force-pushes blocked** and **deletions blocked**.
- **Required conversation resolution** on PRs.
- **Admins ARE enforced** (`enforce_admins=true`, per [ADR-005](adr/ADR-005-code-security-gating-strategy.md) §Decision item 4): no one, including the PO, can push directly or admin-merge past a failing required check. Read 2026-11-29 with `gh api repos/MotWakorb/enhancedchannelmanager/branches/main/protection -q .enforce_admins.enabled` (`true`). A check outage therefore blocks a release until it is fixed, unless the PO deliberately authorizes a change to the protection setting itself. Bead `enhancedchannelmanager-0m06f.2.2` records an admin merge being refused on 2026-08-30 for exactly this reason.
- **PR reviews are NOT required**: solo-maintainer workaround; add a review requirement when contributor count grows.
- **Linear history not required** and **signed commits not required**: matches current merge-commit-tolerant workflow.

To inspect or adjust: `gh api /repos/MotWakorb/enhancedchannelmanager/branches/main/protection`. Full config lives only in the GitHub API (no IaC yet).
