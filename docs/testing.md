# Testing Guidelines

## Test Infrastructure Overview

This project has comprehensive test coverage at three levels.

### Security policy contracts

`backend/tests/unit/test_release_gate_policy.py` executes the exact G1b Bash
step from `.github/workflows/release-cut-gate.yml` with synthetic API pages and
real jq. It checks pagination arguments, one/multiple pages, malformed entries,
HIGH/CRITICAL on any page, inert shell metacharacters, and injected failures at
aggregation, validation/filtering, and counting. It does not query live alerts.

The gate's required projection is an alert object with a positive integer
`number`, nonempty string `html_url`, and an object `rule` containing `id`
(nonempty string or explicit null) and `security_severity_level` (explicit null,
`low`, `medium`, `high`, or `critical`). GitHub leaves `security_severity_level`
out entirely for non-security quality rules, so the key may be absent only when
`rule.tags` is an array of strings that does not contain `security`; such an
alert does not gate. An absent key with missing, null, non-array or non-string
tags, or with a `security` tag, fails. Other missing fields and other
types/values fail before PASS; unrelated response fields are allowed. Explicit
null/low/medium do not gate; high/critical do. The nullable fields and severity vocabulary follow
GitHub's [repository alert schema](https://docs.github.com/en/rest/code-scanning/code-scanning#list-code-scanning-alerts-for-a-repository).
This validates the fields consumed by G1b, not every field in GitHub's schema.

`backend/tests/unit/test_mcp_supply_chain_gate.py` mutates the source policy
checked by `scripts/check_mcp_supply_chain.py`. The MCP Dockerfile must match
the reviewed complete instruction sequence, allowing horizontal whitespace,
backslash continuations and ordinary full-line comments. Quotes remain
significant. Parser directives, extra/reordered instructions, unquoted package
comparisons, alternate shell syntax, simulation/help flags, short-circuit/no-op
paths and later removals are rejected, not interpreted. Recipe changes require
an explicit policy review; this intentionally closed syntax policy is not a
general Docker/shell interpreter or proof of installed final-image packages.
The pinned base, trusted dependency installation and build inputs still matter;
immutable candidate scans on both AMD64 and ARM64 remain blocking, and
publication must promote those verified digests without rebuilding.

`scripts/secret_scan.py` is the repository-wide secret scan (detect-secrets
1.5.0 against `.secrets.baseline`, plus ECM's Xtream URL, numeric-password and
webhook-token rules). It runs as the last step of `Backend Tests` on every
change, docs-only and inert lanes included, and
`backend/tests/security/test_f4ohc_secret_scan.py` proves its rules on planted
made-up values. Updating the baseline or the allowlist:
[`docs/security/secret-scanning.md`](security/secret-scanning.md).

These focused contracts prove their named policy layers only. They do **not**
establish full backend, frontend, browser, Windows-wrapper or image-gate
completion. Full gate completion requires the unmodified gate's terminal
success and matching receipt for the same invocation and tree; subset runs,
explicit skips and interrupted runs must retain those narrower labels.

> **DBAS round-trip test environment** (ECM ↔ live Dispatcharr): a throwaway
> Dispatcharr stack, pinned to 0.35.1 by digest with `zz-throwaway-*` project
> names, + production-shaped seed tooling lives in
> [`tests/dbas-test-env/`](../tests/dbas-test-env/). Strategy and rationale:
> [`docs/testing/dbas-test-env.md`](testing/dbas-test-env.md). Use it to validate
> the round-trip success signal against a real Dispatcharr instead of the
> assumption-encoding mocks in `backend/tests/fixtures/mock_dispatcharr.py`.
> Live proofs against it run one at a time (its host ports are fixed), and each
> run records `/api/core/version/` into its own output with
> `tests/dbas-test-env/record-run-version.py`.

## 1. Backend Tests (Python/pytest)

> **Always run backend tests under the project venv**, not a bare system
> `python3`: `.venv/bin/python -m pytest` (or the path-relative equivalent
> from wherever you're running, since the point is the interpreter, not the cwd).
> The project pins `cryptography` at 42+; a bare system `python3` commonly
> resolves an older `cryptography` (e.g. 41.0.7) that is missing
> `x509.Certificate.not_valid_before_utc` / `not_valid_after_utc` (added in
> cryptography 42). That gap produces 7-9 confusing failures in
> `backend/tests/unit/test_tls_storage.py`: assertion failures on subject/
> validity fields, not an obvious `AttributeError`, because the code under
> test catches the exception broadly. Two engineers independently lost time
> to this (bead `enhancedchannelmanager-vol5d`) before the affected tests
> were given a version-gated skip that names the fix in its reason string.
> If you see that skip fire, you're not on the venv interpreter.

> **Writing a security test that needs a credential-shaped fixture** (a token,
> password, or webhook URL)? See "Credential Fixtures in Security Tests" in
> [`docs/pytest_conventions.md`](pytest_conventions.md) before you write the
> literal. The convention there is now a convention only: the secrets ratchet
> (`scripts/check_secrets.py`) that used to enforce it was removed with the CI
> gate reduction, so nothing fails the build if you ignore it.

Located in `backend/tests/`. **Run them with `scripts/backend-gate.sh`** — see [What the backend gate runs](#what-the-backend-gate-runs) below. Do not hand-type a pytest invocation and report it as the gate.

**Router Tests** (`backend/tests/routers/`): Tests for extracted router modules.
- `test_channels.py`, `test_channel_groups.py` - Channel management
- `test_m3u.py`, `test_m3u_digest.py` - M3U account/digest management
- `test_epg.py` - EPG sources, data, grid
- `test_settings.py` - Settings configuration
- `test_tasks.py` - Task engine, cron, schedules
- `test_stream_stats.py` - Stream probing/health
- `test_stream_preview.py` - Stream/channel preview
- `test_channel_pipeline.py` - Channel Pipeline
- `test_notifications.py` - Notification system
- `test_alert_methods.py` - Alert methods
- `test_stats.py` - Stats and monitoring
- `test_tags.py` - Tag groups and engine
- `test_profiles.py` - Profile management
- `test_normalization.py` - Normalization rules
- `test_journal.py` - Activity journal
- `test_health.py` - Health checks
- `test_streams.py` - Stream listing/providers

**Unit Tests** (`backend/tests/unit/`):
- `test_journal.py` - Journal logging system
- `test_cache.py` - Caching mechanisms
- `test_schedule_calculator.py` - Schedule calculations
- `test_cron_parser.py` - Cron expression parsing
- `test_alert_methods.py` - Alert method logic
- `test_channel_pipeline_engine.py` - Channel Pipeline engine
- `test_channel_pipeline_evaluator.py` - Channel Pipeline evaluator
- `test_channel_pipeline_executor.py` - Channel Pipeline executor
- `test_channel_pipeline_schema.py` - Channel Pipeline schema
- `test_compute_sort_endpoint.py` - Stream sort computation

**Integration Tests** (`backend/tests/integration/`):
- `test_api_settings.py` - Settings API endpoints
- `test_api_tasks.py` - Task scheduler API endpoints
- `test_api_notifications.py` - Notification API endpoints
- `test_api_alert_methods.py` - Alert methods API endpoints
- `test_api_channel_pipeline.py` - Channel Pipeline API endpoints
- `test_api_stream_preview.py` - Stream preview API
- `test_api_csv.py` - CSV import/export API
- `test_normalize_channel_create.py` - Normalization on create
- `test_router_registration.py` - Route uniqueness validation
- `test_lifecycle.py` - App startup/shutdown lifecycle

## What the backend gate runs

**One invocation: `scripts/backend-gate.sh`.** With no arguments it selects the project interpreter, verifies installed backend pins, and uses the same pytest selection/coverage policy as `.github/workflows/test.yml`. The shared implementation is `scripts/gate_runner.py`; `backend/tests/unit/test_backend_gate_contract.py` independently compares its flags with CI and runtime tests check executed argv.

```bash
scripts/backend-gate.sh    # Check exit status AND matching completion evidence below.
```

Two invocations used to circulate — one from `backend/CLAUDE.md` prose, one from CI — differing by **72 collected tests** (bead `enhancedchannelmanager-c9lb9`). Nothing was failing, so it was an instrument gap rather than a live defect, but it is the false-green class: "backend gate green" could be reported by a run that never executed those 72, and the figure looked authoritative because every handover repeated it.

### What the backend gate excludes, and why

Every exclusion is named. A bare "2 deselected" is an unreadable signal.

| Excluded | How | Why |
| --- | --- | --- |
| `tests/e2e/` (10 files) | `--ignore` | Hits a live ECM container on `localhost:6100` and **mutates it**. `backend/pytest.ini` ignores it too, and without `ECM_E2E_LIVE=1` its conftest keeps it from being collected; see [The live backend e2e suite](#the-live-backend-e2e-suite). Even opted in, its result depends on whatever that container happens to be running, so it cannot gate a PR. E2E as a CI gate is deferred to bead `enhancedchannelmanager-2lw25`. |
| `tests/performance/` (2 files) | `--ignore` | Seeds a 250k-row fixture; runs in the dedicated `perf-benchmarks` workflow (`bd-skqln.10`). |
| `test_find_candidate_under_5ms_per_call_for_500_candidates` | `-m "not slow"` | Wall-clock microbenchmark with a 5 ms soft cap. Host contention on a runner false-fails it, and the latency figure is informational, not a gate. Still runs under an explicit `-m slow`. |
| `test_migration_up_down_against_5m_rows` | `-m "not slow"` | Times an Alembic up/down against ~5M `session_telemetry` rows. Local pre-merge only (`bd-skqln.2`); also guarded by `ECM_RUN_VOLUME_TESTS`, so it self-skips even when selected. |

Historical green runs reported `3 skipped, 2 deselected`; full-tree runs reported
9 skipped instead. Counts vary with the tree and environment. They do not prove
dependency alignment; use the installed-pin check below.

### The gate and CI run the suite in parallel

The gate and the required `Backend Tests` check both pass
`--numprocesses=logical` (pytest-xdist, one worker per logical CPU, 4 on
`ubuntu-latest`). Serially the suite reached the job's time limit on slow
hosted runners (bead `enhancedchannelmanager-wf6dq.3`), and the Alpine Python
application job, which runs the unmodified gate in an offline container, grew
past 100 minutes (bead `enhancedchannelmanager-xo5o3`). The flag changes only
how tests are scheduled. The same tests are selected, pytest-cov combines every
worker's data before `--cov-fail-under` is checked, and a worker that collects
a different test list aborts the run instead of passing it.
`test_backend_gate_contract.py` requires that exact spelling on both sides, so
any other xdist option still fails the drift check.

pytest-xdist 3.8.0 and its one added requirement, execnet 2.1.2, are exact pins
in `backend/requirements.txt` (pinned in turn by `sbom/dev/index.json`), so
every aligned venv has them, and like pytest they install into the image's
`/opt/venv`. An existing private venv needs both installed before
`scripts/backend-gate.sh --check-deps` passes again.

Two rules for tests, because the suite runs on several workers at once:

- **Parametrize from an ordered sequence, never a bare set.** A set's
  iteration order follows `PYTHONHASHSEED`, which differs per worker, so the
  workers collect different lists and xdist aborts with "Different tests were
  collected". Write `sorted(SOME_SET)`.
- **Write nothing into the source tree.** Each worker writes a `.coverage.*`
  file when it finishes, while the others are still running, and in `backend/`
  those files appeared in the application-source inventory that
  `test_verify_alpine_application_source.py` walks. CI sets `COVERAGE_FILE`
  under `runner.temp`; the gate, when `COVERAGE_FILE` is unset, points it at
  the invocation's private directory (the one holding `receipt.json`).

### The interpreter is part of the gate

Ambient `python` commonly resolves an older `cryptography` build and **silently self-skips 9 TLS tests** instead of failing, so the run still reports success. The gap is invisible unless you compare skip counts. `scripts/backend-gate.sh` resolves the interpreter itself — `$ECM_PYTHON`, else the repo `.venv`, else (in a git worktree, which has no `.venv` of its own) the main checkout's, derived from `git rev-parse --git-common-dir` — and **refuses to run rather than fall back** to ambient `python`.

The runner checks every exact pin in the current `backend/requirements.txt`
against installed distribution metadata before tests. `--check-deps` runs only
that check. Unsupported or malformed lock syntax also fails closed. No gate
installs dependencies. Use a private aligned venv via `ECM_PYTHON` when repair is
needed; do not update a shared venv while any process uses it. Ambient Python may
bootstrap interpreter discovery but is not an implicit test environment.

### Test-only dependencies

`backend/tests/requirements-test.txt` holds the packages the suite needs that
no image ships. Today that is wsgidav, the WebDAV server
`tests/test_c0fmc_webdav_real_server.py` runs in-process on 127.0.0.1 to test
the WebDAV adapter and the DBAS backup task against a real server over HTTP
and HTTPS (bead `enhancedchannelmanager-c0fmc`). The lock is hash-pinned and
compiled with `backend/requirements.txt` as a constraint; the command is in
`requirements-test.in`. CI installs it with `pip install --require-hashes`
after `requirements.txt`, and `backend/scripts/verify_test_deps.py` fails the
job if wsgidav is missing. Elsewhere, including the Alpine gate, which installs
the image's lock only, those tests skip. Install it into your private venv to
run them:

```bash
uv pip install --python "$ECM_PYTHON" --require-hashes -r backend/tests/requirements-test.txt
```

Neither `scripts/generate_sbom.py` nor the Dockerfile reads this file, so it
changes no SBOM and no image.

### Completion evidence and local quality wrappers

Each invocation prints `ECM_GATE_START` with a unique `run_id` and receipt path in
a fresh temporary directory. A terminal result publishes `receipt.json` with an
atomic rename, then prints a final `ECM_GATE_COMPLETE` containing the same JSON.
Require the actual process exit status, matching start/finish ID, receipt, scope,
tree, interpreter, arguments, and terminal result. A previous successful receipt
or an appended old success line is not evidence for a new run. Never synthesize
`gate.exit` using `echo 0`. Interrupted runs have no receipt; pytest exit 2 is
conservatively classified as interrupted (also covering collection failures).
Failed commands and preflight failures cannot certify success. Receipts are local
run records, not signed immutable-source attestations; keep the tree unchanged
during verification and preserve the full log alongside its receipt.

Tool/harness timeout limits vary; do not assume the historical 10-minute ceiling
or old suite timings. Allocate sufficient foreground time for the current suite.
The runner waits synchronously with 30-second heartbeats and no suite timeout or
automatic retry. Forced cancellation should stop the whole process group/tree.
No marker, no receipt, or truncated output means incomplete verification, even if
an external harness reports zero. See `backend/CLAUDE.md` for the reader contract.

`scripts/quality-gates.sh` and `scripts/quality-gates.bat` share the same policy:
backend syntax and canonical pytest, then explicit frontend `typecheck`, `build`,
and `test`, then Playwright `test:e2e`. A Vite build is not a typecheck. Missing
required tools, test files, or setup fail rather than silently skip or install.
Commands run once with stdout/stderr intact and stop at the first failure.
`SKIP_E2E=1` remains supported but prints `SKIPPED` and records scope
`quality-without-e2e`, never full quality verification. These local wrappers do
not claim full CI parity: CI's frontend lint/coverage jobs remain separate.
Only run Playwright against a test-owned disposable backend, never live ECM.

The offline regression lane uses private synthetic tools and distribution
metadata, not the application or a live database:

```bash
.venv/bin/python -m pytest --noconftest -o addopts= -p no:cacheprovider \
  backend/tests/unit/test_quality_gate_runtime.py \
  backend/tests/unit/test_backend_gate_contract.py
```

This lane tests gate control flow, not application health. The runtime tests use
native cmd entrypoints when run on Windows; a separately named Windows acceptance
test is explicitly skipped elsewhere. Linux results do not certify `.bat`
execution. Windows requires a working project interpreter and installed pins too.

### The subset-run coverage trap

`pytest.ini` sets `--cov=. --cov-fail-under=56`, and coverage is measured over the **whole tree** regardless of what you selected. So *any* subset run exits non-zero even when every test in it passes — a bare `--collect-only` reports `Required test coverage of 56% not reached. Total coverage: 18.39%`. Read as a real failure, that has sent agents off to "fix" a healthy tree.

```bash
scripts/backend-gate.sh --subset tests/unit/test_foo.py -k some_case
```

`--subset` adds `--no-cov` and `--ignore=tests/e2e`, and prints a banner. **A `--subset` run is not the gate** and must never be reported as one.

`--subset` checks its arguments before pytest starts, and refuses (exit 2, no pytest run) when a selection could reach the live e2e suite or the whole tree:

- an empty or blank argument (`""`): pytest reads it as its working directory, the whole backend tree;
- `.`, `tests`, `backend` or any other directory that contains `tests/e2e`: that is the whole tree, not a subset;
- any path at or under `tests/e2e`, with or without a `::` node id: `--ignore` does not apply to paths named on the command line;
- no argument that is an existing file or directory (for example only `-k foo`): pytest would fall back to `testpaths`, the whole tree. The check counts any existing path, an option value included, so it proves that something was named, not that only tests were;
- `@file` argument files and `--pyargs` (either spelling), whose targets the check cannot see;
- options that change what pytest collects or switch off a guard: `-c`/`--config-file`, `-o`/`--override-ini` for `testpaths` or `addopts`, `--noconftest`, and `-p no:skipping` or `-p no:ecm_e2e_guard`, including glued forms such as `-otestpaths=…` and `-qpno:skipping`;
- pytest-xdist options that choose where workers run: `--tx`, `--px`, `--rsyncdir` and `--rsyncignore` (either spelling), and `-o`/`--override-ini` for `rsyncdirs` or `rsyncignore`. A `--tx popen//python=…` or `ssh=…` worker runs under an interpreter `verify_pins` never checked, so the receipt would certify pins the tests did not run against. The error is `WorkerEnvironmentOptionError`. `-n` and `-d`/`--dist` stay allowed: they only schedule among popen workers on the gate's own interpreter;
- the same cases inside `PYTEST_ADDOPTS`, including a blank word such as `''`.

Every argument that does not start with `-` is checked as a possible path, option values included: write `-k=tests`, not `-k tests`. Directories below `tests/` that do not contain `tests/e2e`, such as `tests/unit`, are allowed: the always-on `--ignore=tests/e2e` keeps everything else out, and they cannot reach the live suite. Custom runs (extra arguments without `--subset`) apply the same refusals, except the whole-tree and no-path ones. The full gate's selection is unchanged.

Those checks read tokens, and pytest decides what to collect only afterwards. A symlink under `tests/unit` that points into `tests/e2e` is found by the directory walk and passes both the checks and `--ignore`. So every pytest run the gate starts (full, `--subset` and custom) also loads `scripts/pytest_plugins/ecm_e2e_guard.py` with `-p ecm_e2e_guard`. The gate tells it, through `ECM_GATE_ALLOW_LIVE_E2E` and `ECM_GATE_E2E_DIR`, whether `--allow-live-e2e` was given. Without the flag, it replaces any directory or module that resolves into `tests/e2e` with an empty collector, so nothing there is imported, and then ends the run with a usage error (exit code 4). That covers symlinks, `..` segments, `testpaths` overrides and alternate config files. Loaded outside the gate, without those variables, the plugin refuses to start.

`--allow-live-e2e` lifts only the `tests/e2e` path refusal and prints a warning; see [The live backend e2e suite](#the-live-backend-e2e-suite).

### The live backend e2e suite

`backend/tests/e2e/` talks to the ECM on `localhost:6100`, which on a developer host is the operator's live instance. It writes: it marks notifications read (irreversibly), clears the cache, and creates, runs and deletes a channel-pipeline rule. Reachability is therefore not consent. Without `ECM_E2E_LIVE=1`, `backend/tests/e2e/conftest.py` sets `collect_ignore_glob = ["*"]`, so pytest imports none of the suite's modules, and it deselects any e2e test file named on the command line. Neither depends on the skipping plugin, so `-p no:skipping` cannot turn them into passes. Its `e2e_client` fixture also fails before any request without the opt-in. The conftest probes the container only after the opt-in, and with it the suite still skips when the container is unreachable. `backend/pytest.ini` puts `--ignore=tests/e2e` in `addopts`, so a bare `pytest` does not walk into the directory either. Before this, the suite ran whenever `/api/health` answered (its old `pytestmark` skip in the conftest never applied, since `pytestmark` in a conftest marks nothing).

Run it only against an instance that may be mutated, and name it explicitly:

```bash
ECM_E2E_LIVE=1 scripts/backend-gate.sh --subset --allow-live-e2e tests/e2e
```

Both opt-ins are needed: the runner flag lets the path through, and the environment variable lets the tests run. `--ignore` does not apply to a path named on the command line, so the `addopts` ignore does not block this command. Without `ECM_E2E_LIVE=1`, nothing is collected and the run prints the reason. No CI workflow runs this suite.

### No test looks a name up on the real resolver

Many backend tests use made-up host names (`dispatcharr`, `emby.other`, `rebind.evil.test`) that reach `socket.getaddrinfo` through the SSRF chokepoint, httpx or websockets. On a machine with working DNS such a lookup fails fast as an unknown name. In CI's network-less Alpine sandbox getaddrinfo is slow to fail, and a Dispatcharr call then ran past the 30 s gateway timeout (`test_import_round_trips_flag`, bead `enhancedchannelmanager-2of26`). So the autouse `_real_dns_guard` fixture in `backend/tests/conftest.py` makes every lookup of a name fail at once as an unknown name (`EAI_NONAME`), the answer those tests already expect. Numeric addresses and `localhost` reach the real getaddrinfo, which looks nothing up for them. A test that needs a name to resolve patches `security.ssrf._resolve` (`patch_ssrf_dns`) or `socket.getaddrinfo` itself.

`ECM_TEST_DNS` changes the default. `slow` waits 2 s before failing each lookup as a dead resolver does (`EAI_AGAIN`), which shows which tests depend on a lookup; add `ECM_TEST_DNS_LOG=<file>` to record each one with its test id. `real` leaves getaddrinfo alone. `backend/tests/unit/test_2of26_dns_guard.py` checks that the guard is installed. When this landed, a `slow` run of the full suite found 279 tests in 27 files that look a name up; all of them pass in every mode, and by default none of them waits.

## Backend Test Layers: `integration/` vs `routers/`

These two directories are distinct testing layers. They are not duplicates of each other.

### `backend/tests/integration/`: Shallow, mock-DB layer

Files named `test_api_<domain>.py` and other integration-scoped tests.

- **Client**: `fastapi.testclient.TestClient` (synchronous)
- **Database**: `MagicMock()` session injected via `patch("routers.<module>.get_session")`
- **Depth**: Shallow, asserting API shapes, status codes, and routing without touching real SQL
- **When to add tests here**: Verifying API contracts that can be fully expressed by mocking the DB query results; testing how the router reacts to DB-layer exceptions; lightweight smoke checks that don't require real ORM behaviour

### `backend/tests/routers/`: Deep, real-DB layer

Files named `test_<domain>.py`.

- **Client**: `httpx.AsyncClient` via the `async_client` fixture in `conftest.py` (async)
- **Database**: Real in-memory SQLite (`StaticPool`) via the `test_session` fixture: full ORM round-trips
- **Depth**: Deep, inserting real rows, exercising ORM queries, validating constraints and model
  relationships
- **When to add tests here**: Verifying that endpoints interact correctly with actual database state;
  testing model constraints, ordering, pagination, and FK relationships; any scenario where a
  MagicMock DB session would hide a real ORM bug

### Naming inversion note

Despite the directory names, the `integration/` layer is the **shallower, more-mocked** layer and the `routers/` layer is the **deeper, less-mocked** layer.  This naming reflects historical test organisation rather than the standard "integration = real dependencies" convention.  New tests added here should follow the existing pattern in each directory rather than trying to reclassify tests based on name alone.

### Acceptable duplication

A handful of trivially simple cases (`GET /some/endpoint → 404 Not Found`) are
intentionally present in both layers.  This is acceptable because each copy exercises
different machinery (sync+mock-DB vs async+real-DB) and provides independent signal.
Do not consolidate these just to reduce line count.

---

## 2. Frontend Tests (Vitest)

Located in `frontend/src/`, run with `cd frontend && npm test`

**Hook Tests:**
- `hooks/useAsyncOperation.test.ts` - Async operation management hook
- `hooks/useSelection.test.ts` - Selection state management hook
- `hooks/useChannelPipelineRules.test.ts` - Channel Pipeline rules hook
- `hooks/useChannelPipelineExecution.test.ts` - Channel Pipeline execution hook

**Service Tests:**
- `services/api.test.ts` - API service layer
- `services/channelPipelineApi.test.ts` - Channel Pipeline API service

**Component Tests:**
- `components/channelPipeline/ChannelPipelineTab.test.tsx` - Channel Pipeline page
- `components/channelPipeline/RuleBuilder.test.tsx` - Rule builder
- `components/channelPipeline/ConditionEditor.test.tsx` - Condition editor
- `components/channelPipeline/ActionEditor.test.tsx` - Action editor
- `components/tabs/BandwidthPanel.test.tsx` - Bandwidth panel
- `components/tabs/EnhancedStatsPanel.test.tsx` - Enhanced stats panel
- `components/tabs/PopularityPanel.test.tsx` - Popularity panel
- `components/tabs/WatchHistoryPanel.test.tsx` - Watch history panel

## 3. E2E Tests (Playwright)

Located in `e2e/`, run with `npm run test:e2e` from root

**Test Coverage:**
- `smoke.spec.ts` - Basic smoke tests
- `channels.spec.ts` - Channel management workflows
- `channel-filters.spec.ts` - Channel filter functionality
- `m3u-manager.spec.ts` - M3U playlist management
- `epg-manager.spec.ts` - EPG data management
- `logo-manager.spec.ts` - Logo management
- `guide.spec.ts` - TV guide functionality
- `tasks.spec.ts` - Scheduled tasks
- `settings.spec.ts` - Application settings
- `journal.spec.ts` - Journal/logging
- `stats.spec.ts` - Statistics and analytics
- `alert-methods.spec.ts` - Alert notification methods
- `auto-creation.spec.ts` - Channel Pipeline (spec filename predates the Channel Pipeline rename; not renamed yet, tracked as follow-up enhancedchannelmanager-3udrl)

**Running E2E Tests:**
```bash
npm run test:e2e           # Headless mode (CI/CD)
npm run test:e2e:ui        # Interactive UI mode
npm run test:e2e:headed    # Run in visible browser
npm run test:e2e:debug     # Debug mode with breakpoints
npm run test:e2e:report    # View test report
```

**M3U Changes exclusions seam check (isolated, no live instance):**

```bash
ECM_PYTHON=/path/to/pinned-backend-venv/bin/python npm run test:e2e:m3u-exclusions
```

Requires installed root/frontend npm dependencies, Chromium (`npx playwright
install chromium`) and the backend's pinned Python requirements. The dedicated
config owns ports 42871/42872 and a temporary SQLite database. It runs the built
React app against production Changes routes, while intercepting unrelated app
and upstream APIs. It covers provider identity, reload persistence, bulk search,
external API edits followed by Refresh, all-excluded feedback and clearing.
The same lane also runs `e2e/m3u-digest-include-patterns.spec.ts` (GH #1069):
M3U Digest include patterns saved through the production digest settings route,
shown again after a reload, and an invalid pattern refused by that route.
The backend's auth matrix and MCP tool contracts have separate pytest coverage;
this browser lane uses auth-disabled private state and does not exercise a
deployed sidecar. The spec is excluded from the normal live-server lane.

> **`E2E_BASE_URL` is required. There is no default.** It used to default to
> `http://localhost:6100`, the product owner's LIVE ECM instance holding real
> channel data, so an unset variable silently pointed write-capable specs (a
> channel-number push-down, a cross-group move, a merge, a delete) at
> production (bead `enhancedchannelmanager-536bl`). Config load in
> `playwright-base-url.mjs` now throws before any browser launches or any
> request is made if `E2E_BASE_URL` is unset and `E2E_EXACT_BUILD` is not
> `true`. Set it explicitly:
> ```bash
> E2E_BASE_URL=http://localhost:6100 npm run test:e2e   # explicit opt-in to the live instance
> E2E_BASE_URL=http://localhost:5173 npm run test:e2e   # against a dev server you started yourself
> ```
> Or skip it entirely with `E2E_START_SERVER=true E2E_EXACT_BUILD=true`, which
> builds and serves the checked-out source on its own isolated preview port
> (`127.0.0.1:4173`) and supplies that base URL itself. This is the mode the
> `Screen-Reader-Only Rendering Guard`, `Operator Workspace Release Matrix`,
> `Edit Mode Immediacy Surfaces Guard`, `Edit Mode Numbering Guards` and `Edit
> Mode Session Restore Guard` CI jobs used before those jobs were removed; it
> is now how you run these specs by hand, and it sets no `E2E_BASE_URL`.

### Rendered-CSS regression guards

Ten specs in `e2e/` are not feature tests. They are guards over what a real
browser *renders*, the layer where the project has repeatedly regressed while
every unit test stayed green. They exist because a computed style, or a real
seam crossed in a real page, is the only thing that can prove these claims;
jsdom cannot, and neither can a declaration-level audit.

The first seven rows below are pure rendered-CSS guards. The last three arrived
with the Edit Mode staging and numbering epic and are wider than CSS: one
measures layout, and two cross a UI-to-network seam that no unit suite reaches.
They are tabled here because they share the property that makes this section
worth having, which is that every layer beneath them can be green while the
thing itself is broken.

| Spec | What it pins | Proven red against |
|-|-|-|
| `sr-only-hidden.spec.ts` | `.sr-only` / `.visually-hidden` measure ≤1×1 and are not returned by `elementFromPoint`, **on a cold context with Channel Pipeline never visited** | `.sr-only` moved back into the ChannelPipelineTab chunk (bead `-zncyv`): Dashboard 1004×24, `position: static`, hit-testable; and App.css's 18rem `min-height` on `.main` children reaching the announcer (bead `-3bxzn`): 1×288 |
| `frozen-chrome.spec.ts` | rail 244px, rail label 14px/400, rail icon 20px, header band 45px, route title 20px/700/26px, all measured across ten routes × dark/light/high-contrast × 1600×1000, 1280×800 and 1280×720 | a bare `.primary-sidebar` / `.navigation-label` redeclaration inside `LogoManagerTab.css`: every route visited *after* Logo Manager reported 248px / 15px |
| `route-typography-scale.spec.ts` | every visible text node in a route content pane computes to a P1 size: {20, 15, 13, 11, 10} text, {18, 16, 14, 64} icon | a new 22px site on M3U Manager **and** an allowlisted site silently fixed without deleting its entry (reported as `STALE`) |
| `cross-route-css-leak.spec.ts` | shared-class typography does not depend on route visit order | four historical instances: `.list-header`, `.status-label`, `.group-count`, `.action-btn .material-icons` |
| `contrast-aa.spec.ts` | every visible text node on all eleven routes clears WCAG AA (4.5:1 normal, 3:1 large and non-text glyphs) in dark/light/high-contrast at 1280×720 and 1920×1080, measured as **true composited** contrast (whole ancestor background chain, element and ancestor `opacity`, colours resolved through the compositor rather than parsed) | the three light-theme `--accent-secondary` selected states of bead `-dlavh`: Stats pill 3.68, Settings pill 3.68, Settings rail row 3.25, all against 4.5. It also found two defects nobody had reported: the selected primary-rail row at 4.20 on **every** route, and the Channel Manager probe glyph failing in all three themes |
| `settings-nav-groups.spec.ts` | the Settings drill-in renders the approved six groups in order with `aria-current` and real `#settings/<page>` anchors, and the rail's overflow **contract** holds (it scrolls, Back stays pinned and opaque, the last destination stays reachable) at 1280×720 and 1920×1080 × three themes, expanded and collapsed | the grouped rail at 1099px against a 675px budget at 1280×720 with Back `position: static`: the only exit from Settings scrolled out of view (bead `-70u0r.4`) |
| `control-typeface.spec.ts` | every visible `button`/`input`/`select`/`textarea` on ten routes renders in the SAME resolved face as its nearest text-bearing ancestor (arm 1), and at a size the application chose rather than the user-agent's own control default (arm 2) | arm 1 (bead `-6z299.9`): controls resolving to generic `sans-serif` while surrounding text resolved to `system-ui`, invisible to a `fontFamily` string comparison. Arm 2 (bead `-ul2tp`): 274 of 418 visible controls across the ten routes rendering at Chromium's 13.3333px UA default with arm 1 green throughout |
| `edit-mode-immediacy-surfaces.spec.ts` | three layouts the staged-vs-immediate work introduced: the selection bar still floats from `.selection-action-bar-shell` rather than landing in document flow; the irreversible-action notice claims its own line in `.modal-footer` through the one `:has()` rule that behaviour depends on; and the immediate-action note fits the two dropdown menus and the modal toolbar it is injected into (beads `-kz089`, `-i4yk1`) | jsdom cannot see any of the three. `SelectionActionBar` renders identical DOM whether or not `position: fixed` survived the move onto the shell wrapper, so every component test stays green while the bar drops off the bottom of a scrolled list |
| `edit-mode-numbering-guards.spec.ts` | a real double-click in a real channel list, a real duplicate-number dialog, a real acknowledgement reaching the staged ledger, and an Apply over a colliding final state that issues **no** bulk-commit request at all (beads `-vdxbx`, `-ic884.2`) | the seam, not the layers: `channelNumberPlan.test.ts`, `ChannelsPane.duplicateNumber.test.tsx` and `useEditMode.numberingPreflight.test.ts` are each green on their own side of it. Arm 2 carries its own anti-vacuity control, applying a clean plan first and watching that request go, because "sent no request" is equally satisfied by a dead button or a page that never loaded |
| `edit-mode-session-restore.spec.ts` | a ledger in real `sessionStorage` surviving a real page load, read on the first render of the real `App` inside `ProtectedRoute` and offered back with an account of what no longer applies (arm 1); a ledger stamped with a **different** operator never offered and already gone from the store by first paint (arm 2) (epic `-r93hq`, bead `-jazna`) | arm 2 is the one that matters: two operators sharing a workstation, where handing A's staged edits to B means B applies them under B's credentials and the journal attributes every change to B |

`frozen-chrome.spec.ts` pins **1280×720 as well as 1280×800** because 1280×720
is the minimum supported viewport, and the height is what the Settings drill-in
strains. Both rows are kept; dropping one from a frozen matrix is not free.

```bash
npm run test:css-guard:sr-only            # builds + serves the source; NO backend needed
npm run test:css-guard:frozen-chrome      # needs a live ECM backend
npm run test:css-guard:type-scale         # needs a live ECM backend
npm run test:css-guard:contrast-aa        # needs a live ECM backend; ~10 min, 66 route walks
npm run test:css-leak                     # needs a live ECM backend
npm run test:css-guards                   # all of the above, against a live backend
npm run test:css-guard:settings-nav       # needs a live ECM backend
npm run test:css-guard:control-typeface   # needs a live ECM backend
npm run test:css-guard:edit-mode-immediacy        # builds + serves the source; NO backend
npm run test:css-guard:edit-mode-numbering        # builds + serves the source; NO backend
npm run test:css-guard:edit-mode-session-restore  # builds + serves the source; NO backend
```

**`contrast-aa.spec.ts` pins its data (bead `-wwhhl`).** It no longer measures
whatever the served instance holds. The M3U account and EPG source lists (and
`/api/m3u/server-groups`) are answered by the spec itself, per browser context and
before the first navigation, in two states: EMPTY (the empty states render
deliberately and the Dashboard Sources card is `warn`) and POPULATED (one account,
one source). GETs only, nothing is written to the instance. A route subset can be
run with no backend: `E2E_START_SERVER=true E2E_EXACT_BUILD=true
CONTRAST_AA_ROUTES=dashboard,m3u-manager,epg-manager npx playwright test
e2e/contrast-aa.spec.ts --project=chromium`. That is partial evidence; the gate is
still the full walk against a live ECM, because on a backend-less build the other
routes render error states (for example Stats' hard-coded `#f87171` "Bad Gateway"
text, 2.54 in light) that a live instance never shows.

The three Edit Mode guards do not merely *tolerate* the absence of a backend,
they **refuse** to run with one. Each requires `E2E_EXACT_BUILD=true` and
`E2E_START_SERVER=true`, which build the checked-out source and serve it on the
isolated preview port `127.0.0.1:4173` and supply the base URL themselves, so
none of them can be aimed at an operator's live ECM. That refusal is structural
rather than advisory because of what they exercise: a merge and a CSV import
that delete and create channels, and an Apply path that commits.

Two further browser guards, `control-box-size.spec.ts` and
`filter-select-ownership.spec.ts`, have `npm` scripts (`test:css-guard:control-box-size`,
`test:css-guard:filter-select`) but no row in the table above. That gap predates
this section's last revision and is recorded here rather than left invisible.

**CI status: read this before assuming coverage. Every browser guard in the
table above except `sr-only-hidden.spec.ts` is manual-only.**

The CI gate reduction removed every Playwright job from
`.github/workflows/test.yml` (`Visual Regression`, `Operator Workspace Release
Matrix`, `Screen-Reader-Only Rendering Guard`, `Edit Mode Immediacy Surfaces
Guard`, `Edit Mode Numbering Guards`, `Edit Mode Session Restore Guard`) and
the two Playwright steps that had been bolted onto the `Frontend Tests` job.
One Playwright job has since come back, `Playwright Browser Specs (no
backend)`, and of the guards in the table above it runs only
`sr-only-hidden.spec.ts`; see
[Backend-free browser specs in CI](#backend-free-browser-specs-in-ci) for
what it does run.

- `sr-only-hidden.spec.ts` runs in CI again, in the new job's
  `npm run test:e2e:backend-free` (build 0.18.2-0236). It was red on `dev`
  until then: the `created-channel-profiles-announcer` `.sr-only` element
  measured 1x288 on a cold Dashboard and Settings, because App.css's
  `.main > :not(.route-page-header) { min-height: 18rem }` reached it and the
  utility did not zero `min-height` (bead `enhancedchannelmanager-3bxzn`).
  The clip hid it, so nothing was visible; the box was wrong, not the page.
- `edit-mode-immediacy-surfaces.spec.ts`, `edit-mode-numbering-guards.spec.ts`
  and `edit-mode-session-restore.spec.ts` **used to run in CI** and no longer
  do. The specs, their `npm` scripts and `e2e/fixtures/css-guard.ts` are all
  unchanged, so they still run by hand with
  `E2E_START_SERVER=true E2E_EXACT_BUILD=true`, which builds the checked-out
  source and serves it on an isolated preview port with no backend. Nothing
  runs them for you, and nothing reports when they go red. **All three are
  red on `dev` as of build 0.18.2-0234** (measured with no backend, one
  worker, no retries), which is why the new job does not run them yet: they
  time out waiting for `.channels-pane` to mount.
- `e2e/visual/heatmap.spec.ts`, `e2e/visual/modal-typography-inventory.spec.ts`
  and `e2e/visual/modal-responsive-contract.spec.ts` run in the new job
  (`npm run test:visual:backend-free`). The two modal specs joined in bead
  `enhancedchannelmanager-rfi5g`. Until then they were red on `dev` with no
  product regression behind most of it: the inventory still pinned 84 catalog
  entries after eight dialogs had been catalogued (92), its focus-debt lists
  still named three dialogs whose focus had since been fixed, and the
  `cp-event-sync-review-discard` harness recipe still waited for
  `role="alertdialog"` after the dialog moved to a `ModalOverlay`-owned
  `role="dialog"`. One finding was a product defect: the profile-conflict
  review dialog's bare text rendered at the 16px document default, and it now
  takes the body type role.
- `frozen-chrome.spec.ts`, `route-typography-scale.spec.ts`,
  `contrast-aa.spec.ts`, `cross-route-css-leak.spec.ts` and
  `control-typeface.spec.ts` are **manual-only**.
  This is not an oversight and not a "wire it up later": all five walk every route, and
  Channel Manager's `.channels-pane` never mounts without an API (measured, on
  a backend-less preview build: `waitForSelector('.channels-pane')` times out
  at 60s). They need a live ECM container, which CI does not have; that is the
  same constraint that defers the rest of `e2e/*.spec.ts`, tracked as bead
  `enhancedchannelmanager-2lw25`. When 2lw25 lands a live-service CI
  environment these five are the first specs that should move into it.
- Until then the browser half of the CSS defence runs only when a human
  remembers. Run `npm run test:css-guards` against the running container
  before shipping any change under `frontend/src/**/*.css`.

**These guards measure the build that is being SERVED, not your working tree.**
Point them at the deployed container on `:6100` explicitly. `E2E_BASE_URL`
has no default (see above), so it must be set, and running them against a
container that has not been redeployed since your edit reports the *old*
build's CSS, and the type-scale guard will list the sites you just fixed as
brand-new failures. Observed exactly that: nine sites fixed in the tree still
showed as off-scale on `:6100` because the container predated the fix.

```bash
# sr-only: builds and serves YOUR tree, no container involved. Always exact,
# and E2E_START_SERVER + E2E_EXACT_BUILD already supply their own base URL.
npm run test:css-guard:sr-only

# the others: deploy your build to the container FIRST, then run against it explicitly.
scripts/deploy-frontend.sh
E2E_BASE_URL=http://localhost:6100 npm run test:css-guards
```

**Or serve your own tree and skip the deploy entirely.** `vite preview`
inherits `server.proxy` from `frontend/vite.config.ts`, so it *does* proxy
`/api` to `http://localhost:8000`. With a backend answering there, the whole
guard set runs against the working tree with nothing deployed:

```bash
cd frontend && npm run build && npx vite preview --host 127.0.0.1 --port 4173 &
E2E_BASE_URL=http://127.0.0.1:4173 npm run test:css-guards
```

Measured on bead `-70u0r.4`: `sr-only-hidden`, `frozen-chrome`,
`route-typography-scale`, `cross-route-css-leak` and `settings-nav-groups` all
green this way, including `frozen-chrome`'s full ten-route walk with Channel
Manager's `.channels-pane` mounting normally, so a backend-less preview is not
the constraint the paragraph above assumed. `control-typeface` was verified the
same way under bead `-ae3ms`, the pass that wired it into `test:css-guards`:
all 21 tests across the full seven-spec aggregate passed against a `vite
preview` tree with `/api` proxied to the live container. This corrects an earlier claim that preview "proxies
nothing, so `/api` 502s". That was true of a bare static server, not of
`vite preview`. Use it whenever you must measure rendered CSS *before*
committing or deploying; it is the only way to run these guards against an
uncommitted tree. The caveat that survives is the important one: **these
guards measure the build being SERVED.** Rebuild after every edit, or you are
re-measuring the previous bundle.

**Their allowlist cannot rot.** `route-typography-scale.spec.ts` carries an
allowlist because eight of ten routes have off-scale sites today, and it is
bidirectional on purpose, following the same discipline as TIER 2 of
`frontend/src/cssAudits/sharedClassChunkLeak.audit.test.ts`. A **new**
off-scale site fails; a **stale** entry (its site now renders on-scale) also
fails, with "delete this entry"; an entry whose selector matches nothing fails
unless it is marked `dataDependent`. Fixing an allowlisted site therefore
*requires* deleting its entry in the same commit. Every entry names the bead
that owns it.

**Shared plumbing lives in `e2e/fixtures/css-guard.ts`,** and three things in
it are load-bearing rather than convenience:

1. **One login per spec file.** `backend/auth/routes.py` rate-limits login at
   `5/minute`; these guards open many contexts and a login per context blows
   that budget, surfacing as `Login failed: Too Many Requests`, a flake that
   reads like a broken assertion.
2. **Hash navigation, never `page.reload()`.** Every route tab is a lazy chunk
   whose stylesheet is appended to `<head>` on first visit and never removed.
   A reload discards all of them, resetting the exact state these guards
   observe and silently turning a real failure into a pass.
3. **An explicit `waitFor` on the login gate.** `isVisible({ timeout })` is a
   no-op in Playwright (the option is ignored), so a still-rendering login
   form reads as "not a login page" and the run proceeds into a blank shell.

## 4. Modal harness (dev-only dialog measurement)

`frontend/modal-harness.html` force-renders **every dialog in the app** with
stubbed data, including the many that cannot be reached against a real
instance (no pending merges, empty review queues, no probe results, banner
conditions unmet). It exists so a CSS change touching modals can be verified
against all of them instead of the subset today's data happens to allow.
Introduced by bead `enhancedchannelmanager-xhldy.1` for the P1 type-scale
work; reusable for any later restyle of the same surfaces.

```bash
# Capture / re-capture the baseline (builds the harness, walks all dialogs)
node scripts/measure-modal-typography.mjs

# After a CSS change: what moved?
node scripts/measure-modal-typography.mjs --diff

# Poke at one dialog by hand
cd frontend && npx vite --config vite.harness.config.ts
# -> http://127.0.0.1:5273/modal-harness.html            (index of all dialogs)
# -> http://127.0.0.1:5273/modal-harness.html?dialog=edit-channel
# -> ...&theme=light   ...&live=1 (talk to a real backend instead of the stub)
```

Baseline artefact:
`frontend/src/devHarness/baseline/modal-typography.baseline.json`.

**Every capture is animation-frozen, and captures made before that was true
have untrustworthy GEOMETRY.** `ModalBase.css` opens each dialog with
`modal-container-slide-in` (0.2s, `scale(0.98)` to `scale(1)`), and a capture
taken mid-flight multiplies every box in the dialog by a run-dependent scale
factor. Measured on bead `enhancedchannelmanager-iotbh`: one unfrozen run
reported the 32px close button at seven different sizes across the 81 dialogs,
and a change that could only shrink type by 0.33px moved 214 of 281 boxes by 1
to 11px. The script now suppresses animations and transitions before it
measures, with no flag to turn that off, and stamps `animationsFrozen: true`
into the payload. A capture without that field predates the fix. Two
consecutive frozen runs over an unchanged tree now move 0 of 411 geometry rows.
Typography rows were never affected, since `font-size` and `font-weight` are
not scaled by a transform.

**It is not in the production bundle, and cannot be.** `vite.config.ts` has a
single entry (`index.html`); the harness is built only by the separate
`vite.harness.config.ts` into the gitignored `.modal-harness-dist/`.
`src/devHarness/harnessIsolation.test.ts` fails if any app file imports harness
code or if `vite.config.ts` grows a second entry.

**The dialog list is derived from source, not hand-maintained.** Every
non-test `.tsx` under `src/` is scanned for `modal-container` / `ModalOverlay`
/ `role="dialog"` / `role="alertdialog"`, and
`src/devHarness/harnessCoverage.test.ts` goes RED when a file matching those
markers has no entry in `dialogCatalog.ts`. A dialog added later is therefore
covered automatically, or it breaks the build. It cannot be silently missed.

Adding a dialog to the harness:

1. Add an entry to `src/devHarness/dialogCatalog.ts` (`status: 'stubbed'`, or
   `'gap'` with a reason if it genuinely cannot be force-rendered).
2. Add a recipe to `src/devHarness/dialogRenderers.tsx`. `tsc --noEmit` fails
   until you do. Either render the component directly with stub props, or
   render its host and list the `open` clicks that bring the dialog up.
3. Add stub responses to `src/devHarness/apiStub.ts` if it fetches on mount.

Never change a component to suit the harness. If a dialog cannot be reached
without editing it, record it as a gap.

## Coverage ratchet cadence

Coverage is enforced in CI as a **one-way ratchet**: the current floor is the
baseline measured 2026-04-20 during bead `enhancedchannelmanager-nmlxi`, minus
a small regression buffer. Crossing below those numbers fails the CI job.

### Current thresholds

| Suite | Metric | Measured 2026-04-20 | Threshold | Buffer | Where enforced |
|-|-|-|-|-|-|
| Backend (pytest + coverage.py) | lines | 58% | 56% | 2 pts | `backend/pytest.ini` (`--cov-fail-under=56`), paths in `backend/.coveragerc` |
| Frontend (vitest + v8) | statements | 15.17% | 13% | 2 pts | `frontend/vitest.config.ts` `thresholds.statements` |
| Frontend (vitest + v8) | branches | 14.13% | 12% | 2 pts | `frontend/vitest.config.ts` `thresholds.branches` |
| Frontend (vitest + v8) | functions | 15.28% | 13% | 2 pts | `frontend/vitest.config.ts` `thresholds.functions` |
| Frontend (vitest + v8) | lines | 15.46% | 13% | 2 pts | `frontend/vitest.config.ts` `thresholds.lines` |

Backend measurement: `cd backend && "${ECM_PYTHON:-../.venv/bin/python}" -m pytest
--ignore=tests/e2e -m "not slow" --cov-config=.coveragerc --cov=.
--cov-report=term`, from a checkout (the image no longer ships `tests/`, so
the original `docker exec ecm-ecm-1` form of this command no longer runs),
with the three known-drift deselects from the flake
section above. 2427 tests, 3 deselected.

Frontend measurement: `cd frontend && npm run test:coverage`. 1118 tests across
44 files.

### Rationale for buffer choice

The ideal methodology (from bead `enhancedchannelmanager-nmlxi`) is to wait
~1 week after the CI test-gate landed (`enhancedchannelmanager-t8xw3`) so we
can observe real per-PR coverage numbers rather than the full-suite snapshot.
We didn't have that window. t8xw3 closed the day this bead landed. The PO
approved a single full-suite snapshot with a 2-point buffer as a pragmatic
baseline. Expect slightly churny CI on PRs that touch low-coverage modules
until the first re-ratchet.

### Re-ratchet policy

- **Cadence**: review the thresholds **2-4 weeks after this bead lands**,
  once real PR coverage data exists. Thereafter, review quarterly (aligned
  with the flake sweep).
- **Raise criterion**: if every PR merged in the review window held coverage
  comfortably (≥ threshold + 3 points) on every metric, raise that metric's
  threshold by **~5 points**. Never raise by more than 5 points in one
  review. This gives authors time to respond before the ratchet tightens further.
- **Lower prohibition**: thresholds are **one-way**. Lowering requires
  explicit PO approval and a one-line rationale in the commit message. Do
  not lower "because my PR didn't quite make it". Add tests instead.
- **Per-metric independence**: frontend has four metrics (lines, branches,
  functions, statements). They ratchet independently. A PR that lifts
  function coverage to 20% should raise the function threshold to 15%.
  It does not have to wait for statements to also move.
- **Scope creep guard**: this bead's predecessor (`t8xw3`) explicitly
  excludes retroactively force-testing low-coverage modules. The ratchet
  exists to prevent regression, not to force a coverage sprint.

### Next-iteration upgrade: diff-coverage

The bead scope flagged **diff-coverage** (coverage of CHANGED lines only)
as a likely better gate for a 61K-line codebase: whole-codebase coverage
is noisy for small PRs. This is out of scope for the current ratchet bead
and should be filed as a follow-up. Candidate tools:

- Python: `diff-cover` (PyPI) integrates cleanly with coverage.xml.
- JavaScript/TypeScript: `diff-cover` also consumes v8/lcov output.

When we file the follow-up, the gate becomes "changed lines must hit X%
coverage" with X set conservatively (≥ 80% seems reasonable given the base
rates above) and the whole-codebase thresholds stay as a floor.

### Running coverage locally

```bash
# Backend — from the host. This IS the CI invocation; coverage is auto-enabled
# via pytest.ini addopts, so the ratchet is enforced by the same run.
scripts/backend-gate.sh

# Frontend — from the host.
cd frontend && npm run test:coverage
```

For a quick single-file run, use `scripts/backend-gate.sh --subset <path>`, naming
explicit files (it refuses empty, whole-tree and `tests/e2e` selections). It
adds `--no-cov`, without which the run fails on whole-tree coverage no matter
how the selected tests do. See [The subset-run coverage trap](#the-subset-run-coverage-trap).

If a local run drops below threshold, fix the root cause (add a test, remove
dead code, or adjust .coveragerc omit if the file is genuinely non-runtime).
Do **not** lower the threshold in the config.

## When to Run Tests

- **Backend tests**: MANDATORY for any backend code changes
- **Frontend tests**: MANDATORY for any frontend code changes
- **E2E tests**: the backend-free subset runs in CI on every pull request
  that changes a browser-spec input (see
  [Backend-free browser specs in CI](#backend-free-browser-specs-in-ci)). The
  rest need a live ECM and run only by hand.

## One source of truth per required check

`dev` branch protection requires four status checks: `Backend Tests` and
`Frontend Tests` (from `.github/workflows/test.yml`), and
`CodeQL Analysis (python)` / `CodeQL Analysis (javascript-typescript)` (the
`codeql-analysis` matrix in `.github/workflows/build.yml`). `main` requires
those four plus `Release Cut Gate`.

The set used to be eight. `Operator Docs`, `Version Consistency`,
`Semgrep Lint` and `MCP Server Tests` were dropped from branch protection in
the CI gate reduction; the first three were deleted along with the scripts
they ran, and `MCP Server Tests` still runs in `test.yml` but no longer gates
anything.

**Invariant: each of those names is emitted by exactly one job, and that job
runs on every pull request.**

### What went wrong before (bead `enhancedchannelmanager-5rwzy`)

`test.yml` triggered on `paths-ignore: ['**.md', '.beads/**']` and a sentinel
workflow, `docs-only-pass.yml`, triggered on `paths: ['**.md', '.beads/**']`.
Those two filters look like complements and are not. A pull request touching
both code and Markdown matches both, so every required context existed twice:
once real, once a job whose only step was an `echo`.

Every shipped change carries a `CHANGELOG.md` entry, so nearly every pull
request in this repo has that mixed shape. On PR #797 the duplicate went
live: `Backend Tests` reported **`failure` and `success` on the same commit**,
and the failure was a genuine test defect, not a flake. It was caught only
because the reviewer read every instance of the context individually instead
of trusting the aggregate.

### The shape that replaced it

1. Neither `test.yml` nor `build.yml` has a path filter. Both run on every
   push and pull request to `main` and `dev`.
2. A `detect` job in each classifies the changed file set by calling
   `scripts/classify_changed_paths.py`. That script holds the single
   classifier's explicit inert-path allowlist, which
   previously lived in three `paths` blocks that drifted apart.
3. Every job whose name is a required context **always runs**, so the context
   is emitted exactly once, and gates its expensive **steps** on
   `needs.detect.outputs.code_paths_changed`. On an inert machine-state change the job
   runs no suite; `Backend Tests` still checks out the repository and runs
   the secret scan (`scripts/secret_scan.py`), so it can fail there. On a docs-only change (see "The
   docs-only lane" below) `Backend Tests` runs only the doc-content tests.
4. `docs-only-pass.yml` is deleted.

### Two rules when editing these workflows

- **Never give a required-context job a path filter or a job-level `if:` that
  can evaluate false.** GitHub counts a **skipped** job as satisfying a
  required status check, so skipping is the same hole in a new place. Gate the
  steps instead.
- **Never make a duplicate emitter fail instead.** A second check-run
  reporting failure alongside a real one that passes blocks every mixed pull
  request. The answer is one emitter, not a louder second one.

Jobs that are **not** required contexts (the image builds and scans in
`build.yml`) do skip at the job level on an inert-only change. Promoting any
of them to a required check means converting it to the step-gated shape
first. `MCP Server Tests` is the one non-required job in `test.yml` that keeps
the always-run, step-gated shape anyway, because
`publish-verified-dev-images` needs it and refuses to publish on a skipped
dependency.

`backend/tests/unit/test_classify_changed_paths.py` enforces all of this: it
pins the classifier's accept/reject boundary and its fail-open behaviour, and
it fails the pull request if a required context ever gains a second emitting
job or if `test.yml` / `build.yml` regain a path filter.

### Fail-open, on purpose

The full-suite gate expression is always `needs.detect.outputs.code_paths_changed != 'false'`. If
the `detect` job dies its output is empty, the comparison is true, and the
real work runs. Classifying code as documentation is the dangerous direction,
because it turns a required check green without running the work it is named
for. Classifying documentation as code only costs runner minutes.

### The second verdict: `docs_site_affected`

The same classifier emits a second, independent output. `docs_site_affected`
is true when a changed path is one the published user-guide site is built
from: anything under `docs/user_guide/` or `docs/images/user_guide/`, plus
`docs/index.md`, `mkdocs.yml`, `docs/requirements-docs.txt`, and
`.github/workflows/docs-pages.yml`. That list used to live in the `paths:`
filter of `docs-pages.yml`, where nothing could see it drift out of step with
the mkdocs nav. It lives in the classifier now, and `docs-pages.yml` reads it.

The verdicts are independent: editing `mkdocs.yml` is code-gated **and**
site-affecting, `docs/user_guide/index.md` is docs-only **and**
site-affecting, `docs/testing.md` is docs-only and **not** site-affecting,
and `.beads/issues.jsonl` is inert to all of them.

`docs_site_affected` fails open in the **opposite** direction, to `true`. Its
dangerous verdict is a wrong `false`, which skips the rebuild and leaves the
published site stale behind merged content, so `docs-pages.yml` gates on
`!= 'false'`. A test derives the check from `mkdocs.yml` itself: every page in
the nav must be a path the classifier recognises, so adding a published page
outside the known prefixes fails the pull request rather than quietly
disabling its deploy.

### The third verdict: `docs_paths_changed` and the docs-only lane

Bead `enhancedchannelmanager-wf6dq.29`. A change confined to the audited docs
allowlist (`CHANGELOG.md`, `*.md` under `docs/` outside
`docs/design/evidence/`, and pictures under `docs/images/`; the full table and
the reason for each exclusion are in `docs/shipping.md` step 3a) reports
`code_paths_changed=false` and `docs_paths_changed=true`. On that lane:

- `Backend Tests` installs the backend and runs `pytest -m docs_content
  --no-cov`: every test that reads an allowlisted path, and nothing else.
- `Docs Link Check` runs `mkdocs build --strict` (still advisory).
- `Frontend Tests`, `MCP Server Tests` and both `CodeQL Analysis` checks pass
  without running. No frontend or MCP test reads an allowlisted doc;
  `backend/tests/unit/test_docs_lane_ci.py` scans them and fails when that
  changes.
- No image is built or published, and no version bump, seal record or SBOM
  regeneration is due.

The `docs_content` set is derived from behaviour, not a hand list.
`backend/tests/_docs_lane_guard.py` is loaded by `backend/tests/conftest.py`
in every backend run. It watches every `open`, directory listing and `stat`
a test makes, and fails any test that touches an allowlisted path without the
marker. So a new doc-reading test is red on the pull request that adds it,
until it is marked. Its limits: reads made by a child process are invisible,
a module- or session-scoped fixture is charged to the first test that uses it
(mark the whole module when a shared fixture reads docs), and listing the
repository root is not counted.

`docs_paths_changed` fails open to `true`, like `docs_site_affected`. Every
undetermined input is also code, so in practice an ambiguous change runs the
full suite, which includes the doc-content tests.

### The fourth verdict: `browser_specs_affected`

Bead `enhancedchannelmanager-wf6dq.31`. True when a changed path is an input
to the backend-free Playwright specs: anything under `frontend/` or `e2e/`,
the root `package.json` or `package-lock.json`, a root `playwright*` file, or
`.github/workflows/test.yml`. It fails open to `true`, like the others. Only
the non-required `Playwright Browser Specs (no backend)` job reads it; see
[Backend-free browser specs in CI](#backend-free-browser-specs-in-ci).

### What a green required check actually ran

Because all four required checks gate their real work on
`code_paths_changed`, the check **name** is the same whether a suite ran or not.
`Backend Tests` reads as "the backend tests ran" either way.

So every required job writes one line to `$GITHUB_STEP_SUMMARY` naming what it
did, and the three that produce a JUnit report run
`scripts/ci_junit_summary.py` to put the real test count in that line rather
than a claim:

```
Backend Tests: ran the backend pytest suite. 2147 tests, 0 failed, 0 errored.
Backend Tests: no code-gate input changed, the full pytest suite was NOT run.
Backend Tests: docs-only change: ran only the doc-content tests (pytest -m docs_content), NOT the full suite. 33 tests, 0 failed, 0 errored.
```

The summary changes no conclusion and gates nothing; it makes the rollup
readable without opening each job log.

Two properties keep it from becoming a second source of untruth. Each line
reports the real `steps.<id>.outcome` of the step that does the work, so a job
that died at lint does not claim vitest ran; an outcome that is empty because
the step was never reached renders as `did not run`. And every summary step
carries `continue-on-error: true`, because it runs inside required contexts
and a cosmetic writer must never be the reason a passing suite reports red.
`ci_junit_summary.py` returns 0 on every runtime path, including a missing or
unparseable report. Argparse is the one exception: a malformed invocation
exits 2 before the script's own code runs, which is a wiring bug rather than a
runtime condition, and `continue-on-error` absorbs it either way.

`mkdocs build --strict` **no longer runs at pull-request time.** It ran as a
step of the `Operator Docs` job (bead `enhancedchannelmanager-pb2s4`), and
that job was deleted in the CI gate reduction. The strict build survives only
in `docs-pages.yml`, which runs after the merge to `dev`, so a broken
user-guide link now merges green and surfaces as a failed Pages deploy, the
exact failure mode pb2s4 was filed to remove. `npm run docs:check` is gone
too, along with `scripts/check-operator-docs.mjs`.

**The required-context contract still applies to what remains.** A required
name that no job emits blocks every open pull request permanently, not just
the one that broke it, because `enforce_admins` is true on `dev` and there is
no admin bypass. `backend/tests/unit/test_classify_changed_paths.py::TestWorkflowContract`
pins the four surviving names to the four jobs that emit them, in both
directions: a required name no job emits fails, and so does a second job that
starts emitting one.

## Container Freshness Check

**Before triaging any "test failure" bead that reports failures from
`ecm-ecm-1`, verify the container is actually running current `dev`
HEAD.** This pattern (engineer files a "tests failing on dev" bead;
investigation reveals tests pass locally and the container is stale)
recurred enough times (beads `5dug8`, `0gcu9`, others) that it
deserves its own check (bd-h0wfu).

The container reports its source SHA in two places, populated from
Docker build args at image-build time (`Dockerfile`: `ARG GIT_COMMIT`):

```bash
# Method A — JSON endpoint (no auth required, /api/version is exempt)
curl -s http://localhost:6100/api/version | jq -r .git_commit

# Method B — Prometheus metric label
curl -s http://localhost:6100/metrics | grep ecm_app_info
# ecm_app_info{git_sha="<sha>",release_channel="latest",version="<ver>"} 1.0
```

Compare against `origin/dev`:

```bash
git fetch origin dev
git rev-parse origin/dev
```

**If the SHAs match**, the container is current. Investigate the test
failure as real. **If they don't match**, the container is stale; redeploy
current dev HEAD before triaging:

```bash
# Backend
docker cp backend/main.py ecm-ecm-1:/app/main.py
docker cp backend/routers/. ecm-ecm-1:/app/routers/
docker restart ecm-ecm-1

# Frontend
cd frontend && npm run build
docker exec ecm-ecm-1 sh -c 'rm -rf /app/static/assets/*'
docker cp dist/. ecm-ecm-1:/app/static/
```

Re-run the failing tests. If they now pass, the bead was deploy drift,
not a code defect. Close it without filing a code bead. The
container-first development workflow (per `CLAUDE.md`) means agents
`docker cp` specific files when iterating, so the shared `ecm-ecm-1`
container can lag origin/dev when nobody re-deploys after a merge to
`dev`. The freshness check above is a one-line cure for the entire
class of fake test-failure beads.

The same SHA labels also drive container-drift dashboards in Grafana:
`max by (git_sha) (ecm_app_info)` shows the running build identity, and
an alert can fire when it diverges from the `origin/dev` SHA published by
the build pipeline.

## Quality Gate Commands

```bash
# Backend
.venv/bin/python -m py_compile backend/main.py && scripts/backend-gate.sh

# Frontend
cd frontend && npm test && npm run build
```

`scripts/backend-gate.sh` pins the project interpreter itself and refuses to fall back to ambient `python` — which resolves an older `cryptography` and silently self-skips 9 TLS tests, so the gate would report success either way. Pin the venv for the `py_compile` call too. See [The interpreter is part of the gate](#the-interpreter-is-part-of-the-gate).

## Mock Patch Targets

When endpoints move from `main.py` to `routers/<module>.py`, test mock patches must be updated:
- `patch("main.get_client")` → `patch("routers.<module>.get_client")`
- `patch("main.get_settings")` → `patch("routers.<module>.get_settings")`
- `patch("main.journal")` → `patch("routers.<module>.journal")`
- Same for `get_session`, `get_prober`, `asyncio`, etc.

## Flake Triage Policy

Flaky tests are tests that pass and fail non-deterministically without code changes.
They are treated as **P1 bugs** (per the QA hard rules). The baseline established in
bead `enhancedchannelmanager-tp681` (2026-04-20): 3 consecutive BE + FE runs on
`dev` tip produced zero true flakes.

### What counts as a flake

A test is **flaky** if it changes outcome (pass → fail or fail → pass) across
identical re-runs without any code or data change. Common causes:

- **Timing / ordering**: races, `await asyncio.sleep(...)` assumptions,
  wall-clock comparisons.
- **Shared state**: module-level globals leaking between tests, DB rows not
  rolled back, singleton clients caching values.
- **Environmental**: test expects a file, binary, or network endpoint that is
  only sometimes present. These are **not true flakes**. They are environment
  drift and should be fixed by making the test defensive, not by re-running.

If a test fails identically every run for the same reason, it is **deterministically
broken**. Repair the test or the code. Do not mark it `flaky`.

### Re-run policy (CI & local)

| Scenario | Allowed re-runs |
|----------|-----------------|
| PR check fails on one test, passes on re-run | Re-run **once** to confirm flake. If flaky, file a `flaky`-labelled bead before merge. |
| PR check fails on same test twice in a row | Treat as deterministic break. Do not merge. |
| Local `pytest` / `vitest` reports intermittent failure | Re-run **up to twice**. If it recurs, open a bead rather than silently re-running. |

**Never** use `pytest-rerunfailures`, `vitest --retry`, or equivalent as an
automatic safety net. Retries hide flakes. They are only acceptable as a
temporary mitigation while a bead is open.

### Marking a test as a known flake

1. File a bead (`bd create enhancedchannelmanager "<test path>: flaky — <symptom>"`)
   and add the `flaky` label.
2. If the test blocks the suite, mark it with
   `@pytest.mark.skip(reason="flaky, see bead <id>")` or
   `test.fixme(...)` in vitest. Cite the bead ID in the reason string.
3. Do **not** leave `@pytest.mark.xfail` on flaky tests: xfail masks real
   regressions once the code is fixed.

### Quarterly flake sweep

Every quarter (tracked via recurring beads), the QA persona (or on-call
engineer in its absence) runs the 3-run cadence from bead `tp681`:

1. Pull the current `flaky`-labelled beads list.
2. Execute BE (`scripts/backend-gate.sh`) and FE (`npx vitest run`) three
   consecutive times on `dev` tip.
3. Any test that fails in exactly one of the three runs → new `flaky`-labelled
   bead (or comment on the existing one if already known).
4. Any test that fails in all three runs → it is a real regression; escalate
   to a P0/P1 bug bead in the relevant domain.
5. Revisit the open `flaky` bead list and close anything that is now passing
   three runs cleanly without code change.

### Flake baseline gate for PR reviews

The reviewer SHOULD reject a PR when the CI failure signature includes a test
in the **flagged-in-last-30-runs** list. Those are known-flaky, and the PR
needs a clean re-run (or an explicit note that the flake is unrelated to the
change).

The `Flake List PR Comment` workflow
(`.github/workflows/flake-pr-comment.yml`, bead xq19y) automates this: on PR
open / sync it walks the last 30 `Tests` workflow runs on the PR's base
branch, parses the `junit-backend` and `junit-frontend` artifacts, and posts
or updates a single PR comment listing every test that failed in at least
one of those runs. The comment is identified by a hidden marker and updated
in place, avoiding a comment-storm on rebased branches. The comment is
informational only; it does not gate merge.

Reviewer workflow:

1. Open the PR. Read the **Flake list (last 30 runs on base branch)** comment.
2. If the failing test on this PR appears in that list → re-run once. If
   still fails → investigate; probably unrelated to the PR but do not merge
   until the next CI run is green.
3. If the failing test is **not** in that list → treat as deterministic and
   block the merge until fixed.

Manual fallback (if the automation is offline): pull the list of
`flaky`-labelled open beads with `bd list --label flaky` and apply the same
rule.

### Known baseline flakes (as of 2026-04-20)

**Frontend (vitest):** zero flakes. 1118/1118 tests passed in three consecutive
runs on commit `a35d4f5e`.

**Backend (pytest, `--ignore=tests/e2e -m "not slow"`):** two flaky tests under
`tests/routers/test_observability_middleware.py::TestTraceIdMiddleware`:
- `test_trace_id_appears_in_log_line`
- `test_generated_trace_id_matches_uuidv4_format_in_logs`

Both pass in isolation and fail when run after the second half of
`tests/integration/`. Root cause is contextvar / logging-handler leakage from
an integration test into the observability middleware's capture fixture.
Tracked in bead **enhancedchannelmanager-hhsz0** (`flaky` label, P1).

**Not flakes, but deterministic environment drift (cleared in bead 0gcu9):**

The original three BE tests covered by `enhancedchannelmanager-0gcu9` were:
- `tests/integration/test_api_tasks.py::TestRunTaskWithSchedule::test_run_task_with_schedule_id`:
  referenced a POST route that was removed from `routers/tasks.py`. **Test
    deleted.**
- `tests/integration/test_router_registration.py::TestRoutePrefixes::test_all_routes_under_api`:
  failed because the SPA fallback route `/{full_path:path}` registers only
    when `backend/static/` exists (present in prod image, absent on CI). **Fixed
    by adding the SPA fallback path to `NON_API_ROUTES`.**
- `tests/unit/test_ffmpeg_execution.py::TestExecutionSafety::test_validates_output_path_writable`:
  the code under test promised an output-writability check its docstring
    described. **Resolved by deleting `ffmpeg_builder/execution.py` and the
    whole `test_ffmpeg_execution.py` file: the module was dead code (zero live
    callers; ECM builds ffmpeg command configs but never executes ffmpeg).**

None of these tests need deselection any longer; the 3-run cadence command
below still references the two `test_observability_middleware` flakes tracked
under `enhancedchannelmanager-hhsz0`.

### Full-suite 3-run cadence command

The exact command used for the `tp681` baseline and the quarterly sweep:

```bash
# BE — the gate, plus the flake sweep's own deselects.
scripts/backend-gate.sh \
  --deselect tests/routers/test_observability_middleware.py::TestTraceIdMiddleware::test_trace_id_appears_in_log_line \
  --deselect tests/routers/test_observability_middleware.py::TestTraceIdMiddleware::test_generated_trace_id_matches_uuidv4_format_in_logs \
  -p no:cacheprovider --tb=line

# FE — from host (ecm-ecm-1 has no Node tooling)
cd frontend && npx vitest run --reporter=default
```

Remove the relevant `--deselect` once a flake/drift bead closes.

> **Reading the deselect count here.** This sweep passes two `--deselect`s of
> its own *on top of* the gate's `-m "not slow"`, so it reports **`4
> deselected`**, not 2. That is expected and is the only invocation in this
> repo that should report 4. If a sweep run reports 2, the `--deselect` flags
> did not take effect; if a plain gate run reports 4, something is deselecting
> tests that this table does not name. Either way, find out before reading the
> run as green.

## Backend-free browser specs in CI

Bead `enhancedchannelmanager-wf6dq.31`. The `Playwright Browser Specs (no
backend)` job in `.github/workflows/test.yml` runs the Playwright specs that
need no live ECM. Each of them builds the checked-out frontend, serves it on
a private port, and answers or blocks every API request itself. Before this
job no workflow ran any browser spec, so their regressions merged unseen: two
in release 0220, and a `desktop-visual-repairs` case that stayed red for
about 190 releases.

It runs three `npm` scripts from the repository root, each a separate step so
one red config does not hide the others:

| Script | What it runs |
| --- | --- |
| `npm run test:e2e:verification` | `playwright.verification.config.ts`: the nine specs in its `testMatch` (`operator-shell.spec.ts` joined with 70 tests, backend-free), against per-test synthetic routed backend state (see the next section) |
| `npm run test:e2e:backend-free` | `desktop-visual-repairs.spec.ts`, `edit-mode-checkbox-bounds.spec.ts` and `sr-only-hidden.spec.ts` on an exact build (`E2E_START_SERVER=true E2E_EXACT_BUILD=true`), one worker, no retries |
| `npm run test:visual:backend-free` | `e2e/visual/heatmap.spec.ts`, `modal-typography-inventory.spec.ts` and `modal-responsive-contract.spec.ts` under `playwright.visual.config.ts`; the two modal specs build and preview the dev-only modal harness (`frontend/vite.harness.config.ts`, port 4273) themselves |

**When it runs.** On a pull request or push whose changed paths include a
browser-spec input: anything under `frontend/` or `e2e/`, the root
`package.json` or `package-lock.json`, a root `playwright*` file, or
`.github/workflows/test.yml`. That is the classifier's fourth verdict,
`browser_specs_affected` (`scripts/classify_changed_paths.py`). The job also
requires `code_paths_changed`, so the docs-only lane never runs it, and a
backend-only change does not either. Both gates are written `!= 'false'`, so
a dead `detect` job still runs the specs. It has the always-run, step-gated
shape of `Docs Link Check`: on a change that does not affect the specs it
reports success after a no-op step whose summary says the specs were NOT run.

**It is not a required check.** It is not in branch protection, no other job
emits its name, and `Publish Verified Dev Images` does not wait for it. It
becomes required only after it has run green and stable, by a separate
decision. `backend/tests/unit/test_browser_specs_ci.py` pins the job: its
gate (evaluated against the real classifier's output for docs-only,
backend-only and frontend change sets), its name, its SHA-pinned actions, its
timeouts, its browser cache and its report upload, and the three spec lists.

**On failure** it uploads the HTML reports (`playwright-report/<script>/`),
`test-results/`, `test-results-visual/` and the verification config's
temporary output as the `playwright-browser-specs` artifact. The browser
install has its own 10-minute timeout, because `playwright install
--with-deps` once hung for 2h35m on a dev run; the job's is 45 minutes.
Chromium is cached by the Playwright version the root lockfile pins, written
only by dev pushes. The job runs on `ubuntu-24.04`, not `ubuntu-latest`:
`ubuntu-latest` is Ubuntu 26.04, where Playwright 1.59.1 refuses to install
Chromium. That is how its first run on a pull request failed, in the install
step. Move it back once the pinned Playwright supports the newer image.

**How the set was chosen.** Every spec in `e2e/` was run on an exact build
inside a throwaway `node:22` container (npm 10) where nothing listened on
`:8000` or `:6100`, with no retries. The default config ran 1089 tests in 68
files (`channel-name-mappings.spec.ts` excluded, since it refuses to load
without an `ECM_PYTHON` fixture backend). Only six files passed in full;
two of them, `task-notification-lifecycle` and `verification-helpers`,
already run under the verification config. Of the other four, the job
runs the two that are designed to run with no backend:
`desktop-visual-repairs` (236 tests) and `edit-mode-checkbox-bounds` (3).
`sr-only-hidden` (2) joined in build 0.18.2-0236, once its announcer defect
was fixed. Unlike the other two it lets every data request fail rather than
answering it, but that is the mode it was written for: the guard measures the
hiding utility's box on a cold context, which needs no data, and
`e2e/fixtures/css-guard.ts` stubs only the auth posture so the shell mounts.
`frozen-chrome` and `control-typeface` also passed, but they are built to
measure a live app and let `/api` fail rather than answering it, so a pass
without a backend is not yet known to mean what it means with one; they stay
manual. The verification config passed 71 of 71. Everything else either
timed out waiting for data, needs a running app (`export`, `dummy-epg`,
`settings-nav-groups` among them; `operator-shell` joined the verification
config later, once it ran backend-free), or is red on `dev` as
recorded in the CI status list above.

To run the job's set by hand:

```bash
npm ci && npm ci --prefix frontend && npx playwright install --with-deps chromium
npm run test:e2e:verification
npm run test:e2e:backend-free
npm run test:visual:backend-free
```

## Verification-Signal E2E Lane (rdnia.2 / rdnia.3)

Run only the navigation/readiness and task-notification verification controls:

```bash
npm run test:e2e:verification
```

This uses `playwright.verification.config.ts`: one Chromium worker, zero retries,
a fresh temporary frontend build, and an owned preview listener at
`127.0.0.1:42871` (`strictPort`, no reuse of existing servers). Set `TMPDIR` to a
private existing directory to retain the build and failure artifacts there.
It does not start a Python backend or use the project's/live database. It uses
the existing Playwright/Vite dependencies, not an additional test framework.
The root `npm run test:e2e` gate runs this lane after the normal E2E lane;
the normal config excludes the two browser specs that require this private
fixture. `SKIP_E2E=1` still means these browser checks were not run.

For the smaller, browser-free helper lane (the URL is only required by the
normal config; these two specs never navigate to it):

```bash
E2E_BASE_URL=http://127.0.0.1:42871 npm run test:e2e:verification-helpers
```

The committed controls execute `navigateToTab` and the actual enabled/disabled
spec callbacks. They cover missing content with a surviving shell, one bounded
blank-shell recovery, repeated absence, stuck loading, unknown routes, exact
current route roots, original error context, terminal task success versus
failure/cancellation/timeout, pre-click completion arming, and both original
notification-setting booleans on success and failure. In-memory mutations of
terminal-success validation and `finally` restoration must be rejected by the
same callback controls.

The browser lane renders the checked-out application with **per-test synthetic
routed backend state**. API traffic is never passed through; unexpected writes
and off-origin requests are blocked and fail teardown, WebSockets are closed,
and service workers are blocked. The fixture refuses ordinary/live config
before navigation. There are no persisted credentials, Database Cleanup runs,
or global notification deletes. The original `show_notifications` boolean is
restored in `finally`, and the test page and routed state are torn down even
after a hung execution. Transient toast dismissal only makes the bell reachable;
it does not delete persisted notification-center records.

Completion follows the native endpoint contract: `POST /api/tasks/{id}/run`
awaits execution and returns `TaskResult` (`backend/routers/tasks.py`), not an
enqueue ID. The test arms that exact task POST response before Run Now, requires
HTTP 200 plus clean terminal success and valid timestamps, then waits for the
Run Now/Cancel controls to settle after the consumer's task-list refresh. It
fetches the bell list, lets React commit, and only then observes notifications.
The disabled test also watches for a forbidden rendered notification for one
second. This is bounded UI absence, not a guarantee against later backend
emission; live task scheduling/emission semantics and notification matching
improvements tracked separately are outside this lane's claim.

Rendered controls include an actual six-second delayed response, a permanently
held response, failed/cancelled responses, a held post-run refresh, a late DOM
notification, Settings' alternate navigation rail, and synthetic login
success/refusal. The synthetic navigation failures shorten only their injected
Page deadlines to 250 ms; they do not change `base.ts` timeout policy.

**Configured waits are not measured speedups.** The previous notification
callbacks contained 9.6 s / 8.8 s of fixed sleeps (disabled/enabled). They now use
milestones with a 15 s run-response wait and a 1 s disabled-observation window,
not a guessed 5 s task duration. Missing content with a visible shell previously
spent a 15 s content wait plus 1 s and incorrectly succeeded; it now rejects at
the content deadline. Healthy navigation has no fixed sleep. Compare real
browser timings only within the same rendered fixture and machine; do not
present these configured wait differences as measured end-to-end improvements.
