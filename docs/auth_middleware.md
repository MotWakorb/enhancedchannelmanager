# Global Auth Middleware

All /api/* endpoints are secure-by-default via middleware. Public access is classified by `main._is_auth_exempt_request`.

ECM uses a global auth middleware in `main.py` that blocks unauthenticated requests to all `/api/*` paths unless explicitly exempted.

**Why:** Before this, auth was per-endpoint via DI dependencies. Most routers had no auth at all. New endpoints were silently public. The middleware makes the default secure.

**How to apply:**
- New endpoints are automatically protected: no auth dependency needed
- Method-independent public paths live in `AUTH_EXEMPT_PATHS` in `main.py`. The classifier also permits GET-only generated XMLTV feeds, described below.
- The middleware respects `RequireAuthIfEnabled` semantics: skips enforcement when `auth.require_auth=False` or `auth.setup_complete=False`
- Token validation uses `decode_token_safe()` from `auth/dependencies.py` (non-raising, returns payload or None)
- Only an access token authenticates a request. `decode_token_safe()` and `get_current_user` both decode through `auth.tokens.decode_access_token`, which refuses any JWT whose `type` claim is not `"access"`. A refresh token is signed with the same key and lives for days, so before bead uwwtp it could be sent as a Bearer token or `access_token` cookie, and it kept working after logout. The bare `decode_token` is for the refresh route only; its callers are an allow-list in `backend/tests/unit/test_uwwtp_decode_token_call_sites.py`
- Refresh tokens carry `auth_epoch`, and `/api/auth/refresh` refuses one whose epoch is not the account's current epoch. A token minted before the claim existed is read as epoch 0
- Per-endpoint `RequireAuthIfEnabled` / `RequireAdminIfEnabled` DI dependencies still exist for role-based checks (e.g., admin-only routes in `backup.py`). A new write route also needs a role decision; see "Roles on write routes" below.

**The exempt set is pinned by a test.** `AUTH_EXEMPT_PATHS` uses an exact
string match, with no prefix logic and no second layer behind it for routers
that carry no dependency of their own. Its
contents are snapshotted in
`backend/tests/test_auth_exempt_paths_snapshot.py`, so adding a path requires
editing that file in the same commit. The failure message is the review
checklist. This exists because adding a data route to that set was otherwise a
one-line, silent, total-exposure change that shipped with green CI, and because
`/api/backup/restore-initial` (a full `journal.db` replacement, admin password
hashes included) really was in that set until bead
`enhancedchannelmanager-lf29s`.

Exemption never skips the MCP sidecar check described below: it runs ahead of
the exemption. A route that can authenticate must still not be exempt. `GET` and `PUT
/api/auth/admin/settings` were exempt until bead
`enhancedchannelmanager-04c0u.15` even though their `auth.routes.require_admin`
dependency always demanded a token, and the exemption let the MCP sidecar's
backend credential read the authentication settings and turn `require_auth`
off. `test_no_exempt_route_consults_a_token` in the same file now fails if an
exempt route depends on `get_current_user`.

## The MCP service principal: default-deny allow-list

The MCP sidecar authenticates to the backend with a private backend key (not
the operator-facing MCP API key, which the middleware refuses outright). That
key resolves to a transient, admin-equivalent service principal, restricted by
the method and route-template allow-list in `auth/mcp_capabilities.py`:
`MCP_ALLOWED_ROUTES` is every route the sidecar may call, and every other route
refuses it. A route added to the backend is refused to the sidecar until it is
allow-listed. `MCP_REFUSED_TOOL_ROUTES` records the routes an MCP tool calls
that are deliberately refused anyway (backups, outbound destinations and
source credentials, one-shot pipeline runs), so the tool can explain the
refusal.

The allow-list is enforced at two layers, and either alone refuses every route
off it:

- `auth_middleware` checks every `/api/` request that presents the sidecar key,
  before the `require_auth` branch and before the exemption check. It applies
  in every mode: authentication required, authentication off, first run, and
  on exempt paths. While authentication is required it also verifies the
  sidecar's signed request claim for an allow-listed route.
- `auth.dependencies.get_current_user`, the only place the service principal
  is created, checks the allow-list again with the middleware's own route
  resolver, so both layers classify a request identically.

A refusal is `403` with the body
`{"detail": "The MCP service principal is not authorized for this operation; a human operator admin is required"}`,
unless the route's gate already refuses the MCP principal with a message naming
its own surface (`reject_mcp_service_principal=True` on
`require_admin_if_enabled`, and `require_authenticated_human_admin`). Then the
refusal carries that message in every mode, so the operator learns which
surface refused.

`POST /api/channels/bulk-commit` is allow-listed, but each of its operation
types makes the same change as one direct route, so it is also checked per
operation. `MCP_BULK_COMMIT_OPERATION_ROUTES` maps each operation type to that
route, and the sidecar may apply an operation type only when the route is on
`MCP_ALLOWED_ROUTES`. A batch with any other operation type, or a type with no
entry, is refused whole with a `403` that names the refused types, before any
work and in every mode. Today that refuses `setProfileMembership`,
`restoreChannelGroup` and `clearStreamStats` (bead
`enhancedchannelmanager-dfq2g`). Human callers are unaffected.

`PATCH /api/channel-groups/{group_id}` is allow-listed for the MCP
`rename_channel_group` tool, which also allows bulk commit's
`renameChannelGroup` (bead `enhancedchannelmanager-spdn1`). The route forwards
its whole body to Dispatcharr's channel group PATCH, which can change more than
the name, so the sidecar may send only the fields in
`MCP_CHANNEL_GROUP_UPDATE_FIELDS` (`name`). A request from it with any other
field is refused whole with a `403` naming those fields, before Dispatcharr is
called and in every mode. Human callers are unaffected.

The task routes get the same check per task: running, cancelling and
scheduling (`POST /api/tasks/{task_id}/run`, `/cancel`, `/schedules`, and
`DELETE /api/tasks/{task_id}/schedules/{schedule_id}`). `MCP_TASK_ROUTES` maps
each task to the direct routes whose change it makes, and the sidecar may use a
task only when every one of those routes is on `MCP_ALLOWED_ROUTES`. A task
with no entry, an unknown task id included, is refused. The refusal is a `403`
naming the task and the route, before any work and in every mode. Today that
refuses `auto_creation` (the one-shot pipeline run; MCP runs the pipeline
through prepare and commit), `yaml_backup`, `journal_noise_purge` and
`m3u_digest`, besides the privileged cleanup and DBAS tasks (bead
`enhancedchannelmanager-8mijk`).
`backend/tests/routers/test_8mijk_mcp_task_scope.py` fails until a newly
registered task is classified. The MCP `run_task`, `cancel_task`,
`create_task_schedule` and `delete_task_schedule` tool descriptions list the
refused tasks, and
`backend/tests/routers/test_oqda9_mcp_task_tool_refusals.py` fails when a
list differs from the set the server refuses, computed from these tables (beads
`enhancedchannelmanager-oqda9` and `enhancedchannelmanager-jzy5y`). Allowing a
task back therefore means updating all four tool descriptions too.

A task's run and schedule parameters overlay its stored configuration for that
run, so the sidecar may pass each task only the parameters
`MCP_TASK_PARAMETERS` names for it (bead `enhancedchannelmanager-spdn1`). A task
with no entry there is refused even when its routes are allowed, so allowing a
task also takes a parameter decision, and
`backend/tests/routers/test_spdn1_mcp_task_parameters.py` fails until it has
one. `MCP_STORED_CONFIG_TASKS` (`popularity_calculation` and `stats_v2_rollup`)
are allowed although no route the sidecar may call makes their change, and take
no parameters: `stats_v2_rollup`'s `raw_retention_days`, `max_days_per_run` and
`prune_batch_size` would let a caller prune raw telemetry. A run
(`POST /api/tasks/{task_id}/run`) or a new schedule
(`POST /api/tasks/{task_id}/schedules`) from the sidecar with any other
parameter is refused whole with a `403` naming those parameters, before any
work and in every mode. Running a stored schedule by `schedule_id` stays
allowed, since a human wrote its parameters. Human callers are unaffected.

`PUT /api/m3u/digest/settings` is allow-listed, but the sidecar may not send a
digest (the `m3u_digest` task and `POST /api/m3u/digest/test` refuse it), and an
M3U refresh it may start sends the digest at once when the frequency is
`immediate`. So the sidecar may not change the delivery settings listed in
`MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS` (`enabled`, `frequency`,
`email_recipients`, `send_to_discord`, `send_to_webhook`): otherwise it could
pick the recipients, switch immediate delivery on, and refresh an account. A
request that changes any of them is refused whole with a `403` naming them,
before any write and in every mode. A field sent with its stored value is not
a change. The content settings (which changes a digest reports, its threshold
and its account scope) stay open to it, and human callers are unaffected (bead
`enhancedchannelmanager-0wttx`).

With authentication off this refuses the sidecar on routes an anonymous caller
may still use. That is deliberate: the key is an automation credential for the
MCP tools, and default-deny means it reaches those tools' routes and nothing
else, whatever the human-auth mode allows anyone else.

Two tests keep the list honest. `backend/tests/unit/test_mcp_sidecar_allow_list.py`
derives the routes the MCP server calls from its source and fails when a tool
calls a route on neither list, when an entry on either list is no longer
called, or when an entry matches no registered route.
`backend/tests/routers/test_mcp_sidecar_default_deny.py` sweeps every registered
`/api/` route in every mode with the handler stubbed out, and fails if the
sidecar credential is admitted off the allow-list, or if a human admin or an
anonymous caller meets the sidecar refusal.

## Roles on write routes: install-wide writes are admin-only

The middleware checks authentication, not role. A write route with no admin
dependency is open to every signed-in user. The policy since 2026-12-25 is
that non-admins don't use ECM, so a write that changes something every user
shares is admin-only when authentication is on (beads
`enhancedchannelmanager-69z37`, `-suwcv`, `-vrjwg`).

**How to gate a write route.** Use `auth.require_admin_for(action)`:

```python
_ADMIN_GROUP_WRITE = require_admin_for("change channel groups")

@router.post("", dependencies=[_ADMIN_GROUP_WRITE])
```

It is `RequireAdminIfEnabled` with a non-admin `403` that names what was
refused: "Only an administrator can change channel groups. Nothing was
changed. Ask an ECM administrator to do it." Name the thing in words an
operator recognises, never a record id. Like `RequireAdminIfEnabled`, it no-ops
with authentication off and admits the MCP service principal. The principal's
effective authority stays with `auth.mcp_capabilities`, so gating a route this
way never breaks an MCP tool that the capability matrix allows.

A router module that does not already import `auth` must not start: every
router is in an import cycle with `auth` through the `routers` registry, and a
new import edge is a new CodeQL cyclic-import alert. Put its writes on a
separate `APIRouter` and list it in `routers.ADMIN_WRITE_ROUTERS` with its
action. `main` mounts each entry with `require_admin_for(action)`. The Event
Sync team aliases and the stream and channel profile writes work this way.

**Every write route has a recorded role.**
`backend/tests/test_write_route_roles_inventory.py` walks the live app and
fails when a `POST`, `PUT`, `PATCH` or `DELETE` route is neither admin-gated nor
listed in `OPEN_WRITES` with a category and reason:

| Category | Meaning | Examples |
|-|-|-|
| `per_user` | Changes only the caller's own account or session | change password, `PUT /api/auth/me`, link or unlink an identity, logout, token refresh, the client-error and session-start beacons |
| `public_flow` | Runs before there is a session, with its own guard | login, setup, forgot and reset password, first-run restore |
| `no_stored_write` | A POST that computes or reads and stores nothing | rule analyze and validate, previews, `POST /api/epg/match`, `by-ids` reads |
| `handler_gated` | Refuses a non-admin change in the handler | `POST /api/settings` (field-level, bead 69z37) |

No category leaves an install-wide write open. The sixteen that bead vrjwg
parked as follow-ups (the stream probe controls, dismissing probe failures,
popularity recalculation, cache invalidation, and notification create, delete
and read state) are admin-only since bead 5k016. Notification read state is
stored once for the install, not per user. The cache and notification writes
are on their own routers in `routers.ADMIN_WRITE_ROUTERS`.

`tests/test_admin_gate_inventory.py` still records the MCP verdict of every
admin-gated route. A newly gated route goes in both files.

## Generated XMLTV feeds

Dispatcharr and other XMLTV consumers can fetch these read-only feeds without
an ECM session even when `require_auth` and `setup_complete` are both true:

- `GET /api/dummy-epg/xmltv`: combined output for enabled profiles.
- `GET /api/dummy-epg/xmltv/{profile_id}`: output for one profile, with an ASCII
  numeric ID.

A single trailing slash is permitted so FastAPI can redirect to the canonical
URL. Matching uses the decoded ASGI scope path, as routing does; query strings
do not change the grant. There are no filename or gzip feed routes. HEAD and other
methods do not receive this exemption. Profile listing/configuration, preview,
generation commands and `/api/epg/*` retain their existing authentication rules.
The MCP client-key refusal still runs before public-request classification.

These URLs expose generated channel names and programme listings to anyone
who can reach ECM. They carry no session credential or feed token. The UI's
copy-URL and Add to Dispatcharr actions use these paths directly.

The method-specific route inventory is pinned in
`backend/tests/test_auth_exempt_paths_snapshot.py`; auth-enabled middleware and
handler behavior is covered by
`backend/tests/integration/test_dummy_epg_feed_auth.py`.

## What `require_auth: false` permits

`require_auth: false` is a real, supported ECM operating mode, not a bug state.
Setting it means **the instance serves its API to anyone who can open a socket
to it.** Run it only on a network you trust, and read this section before you
do. (An incomplete first-run setup, meaning `setup_complete: false`, has the
same effect and the same rules; the middleware and every gate below treat the
two conditions identically.)

PO decisions, 2026-08-13 (bead `enhancedchannelmanager-jy006`) and 2026-08-15
(bead `enhancedchannelmanager-2u4e0`).

### What is open

Effectively the whole API. `GET`/`POST /api/settings`, `/api/channels`,
`/api/streams`, `/api/journal`, `POST /api/backup/restore` (a wholesale config
write), `GET /api/backup/create` and `/export` (which emit an archive
containing your stored settings), `POST /api/settings/reset-stats`, the cloud-
and sync-target CRUD, most alert-method CRUD, and the two TLS status reads are
reachable **without any credential** while the mode is on. Creating or updating
an ntfy destination is an exception on an owned instance, described below. Assume that
anything the API can read, an anonymous caller on the same network can read,
and anything it can change, they can change.

Secret redaction still applies. The `*_configured` booleans, the alert-method
`config` masking (bead `9kwzp.13`) and the `9ej7f` settings redaction do not
depend on authentication, so an anonymous read does not hand over stored
credential *values*. It does hand over everything else.

### What is still refused

Three classes of surface require a real, human, authenticated admin even when
`require_auth` is false.

**Identity primitives** (jy006). Each one leaves the caller holding a
credential or a key that keeps working *after* you turn authentication back on:

| Surface | Route(s) | Why |
|-|-|-|
| Initial restore | `POST /api/backup/restore-initial` | Replaces `journal.db` wholesale: the `users` table and every admin password hash with it. |
| MCP service credential | `POST` / `DELETE /api/settings/mcp-api-key` | Mints or destroys a persistent, admin-equivalent bearer credential the middleware accepts across the whole `/api/` surface. |
| TLS certificate and key material | `/api/tls`: `GET /settings`, `POST /configure`, `/request-cert`, `/complete-challenge`, `/upload-cert`, `/renew`, `/https/start`, `/https/stop`, `/https/restart`, `DELETE /certificate` | Installs a caller-supplied private key as the instance's TLS identity, and holds the DNS-provider credentials that issue it. |

**Connection tests** (2u4e0). Each one reaches the network with credentials
your instance already stores, to a host the caller can often name, and reports
the upstream verdict back, so an anonymous caller can spend a secret they never
had to learn and read an in-band port scan off the reply:

| Surface | Route(s) |
|-|-|
| Dispatcharr, SMTP, Discord, Telegram | `POST /api/settings/test`, `/test-smtp`, `/test-discord`, `/test-telegram` |
| Media servers | `POST /api/settings/emby/test-connection`, `/plex/test-connection`, `/jellyfin/test-connection` |
| Alert methods and the M3U digest | `POST /api/alert-methods/{id}/test`, `POST /api/m3u/digest/test` |
| Backup upload targets | `POST /api/cloud-targets/test`, `POST /api/cloud-targets/{id}/test` |
| DNS provider | `POST /api/tls/test-dns-provider` |

**ntfy destination writes.** Creating or updating an ntfy alert method on an
owned instance requires a signed-in human admin because the topic and optional
token grant delivery capability. This applies even when `require_auth` is
false. A genuine first-run instance with no operator identity retains anonymous
setup access.

**Diagnostic artifacts.** `POST /api/channel-pipeline/debug-bundle` and `GET
/api/channel-pipeline/debug-bundle/{job_id}` always require an authenticated
human admin. They do not admit the MCP service principal, and they have no
first-run/no-identity carve-out. A job is bound to the user id that started it;
another admin cannot poll or download it.

The line is not "how destructive is it." `POST /api/settings` and `POST
/api/backup/restore` are both open and both do real damage.

**What this costs you.** On an auth-disabled instance that has a user account,
a browser that is not signed in now gets `403` from **every Test Connection
button in Settings**, where it used to get a result. Nothing is permanently
lost: browse to `/login`, sign in, and every one of them works again, with
`require_auth` still false. An instance that never created a user is
unaffected, per the carve-out below. Until 2026-08-15 all twelve of those
routes were anonymous in this mode, which made a single router contradict
itself: `POST /api/tls/test-dns-provider` would exercise your stored
DNS-provider credentials and enumerate your zones for anyone on the network,
while `GET /api/tls/settings`, which merely shows those credentials *masked*,
was refused.

The identity and connection-test mechanism is `enforce_when_auth_disabled=True` on
`auth.dependencies.require_admin_if_enabled`, carried by
`RequireHumanAdminForServiceCredential`, `RequireHumanAdminForTLSMaterial` and
`RequireHumanAdminForOutboundTest`. `restore-initial` implements the same rule
in its handler (`routers.backup._guard_initial_restore`) because it must also
survive a damaged `setup_complete`. All of them share one ownership predicate,
`auth.dependencies.instance_has_operator_identity`.
Debug bundles instead use `require_authenticated_human_admin`, which always
chains `get_current_user` and therefore never enters an auth-disabled
short-circuit.

Profile-conflict review is deliberately stricter. Its
`RequireHumanAdminForOperatorDecision` gate uses `always_require_auth=True`, so
the no-identity carve-out below does not apply: selecting which upstream profile
set becomes authoritative is a human decision, not first-run administration.
A headless instance must create an operator identity and sign in before listing
or accepting those reviews.

### The carve-out: instances with no operator identity

The identity primitives and connection tests still serve an anonymous caller on an instance that holds **no**
operator identity: no user row, and `setup_complete` false. That is a genuine
first run, or a deliberately headless deployment that runs with authentication
off and never creates a user. Without the carve-out these routes would be
permanently unreachable there with no in-band recovery, because the only way to
obtain an admin would be to run the setup wizard and thereby abandon the
posture you chose.

The predicate fails **closed**: if the `users` table cannot be read, the
instance is treated as owned.

### Consequences to expect

- **You can still sign in.** `POST /api/auth/login` and `get_current_user`
  carry no `require_auth` short-circuit, so an operator can authenticate
  normally on an auth-disabled instance and reach every refused surface above.
- **The web UI offers you a login at `/login`.** When `require_auth` is false,
  `ProtectedRoute` renders the app without demanding a session, so you are
  anonymous by default and the TLS and MCP settings sections render as
  non-admin. Browse to `/login` and sign in, and they become usable without
  turning `require_auth` back on. Bead `enhancedchannelmanager-p388h` added
  that route; before it, `/login` was rewritten to `/` in this mode, which left
  the three surfaces above reachable by API but not by UI. The login form is
  offered only once the instance holds an operator identity, since there is
  nothing to sign in to before that. This is also why
  `PUT /api/auth/admin/settings`, the route that toggles the mode, has always
  required a token.
- **Test Connection buttons need a session.** This is the one behaviour change
  an operator running this mode will notice, and it is described under "What
  this costs you" above. The `[AUTH]` log line naming the refused method and
  path is what to look for if a button starts returning `403`.

Behaviour is pinned in
`backend/tests/routers/test_jy006_auth_disabled_identity_primitives.py` and
`backend/tests/routers/test_backup.py::TestRestoreInitialIdentityGate`.

## Known limitation: BaseException containment can't cover outer middleware bodies

`BaseExceptionContainmentMiddleware` (`backend/main.py:205`) is registered
**first**, which under Starlette's `add_middleware` (later registration =
more outer) makes it the **innermost** user middleware: wrapped directly
around the router, inside the same asyncio task that runs route handlers and
their dependencies. That position is what lets it catch a
`SystemExit`/`KeyboardInterrupt` raised by handler code before
`asyncio.Task.__step` re-raises it out of the event loop and silently kills
the process with `ExitCode 0` (see `exit_diagnostics.py` for the full
mechanism).

It structurally **cannot** cover the bodies of the `@app.middleware("http")`
functions registered outside it, including `auth_middleware` itself
(`backend/main.py:544-577`), where `decode_token_safe` runs on the exact
concurrent-cookie path from the original GH #546 repro. Each outer
`BaseHTTPMiddleware`-style middleware body executes in its own task, outside
the guard's task boundary; no registration order can bring an outer
middleware body inside a guard that only wraps what's nested beneath it.

This is a known, accepted structural ceiling of Starlette's
`BaseHTTPMiddleware` model, not a defect in the containment fix. Closing it
is a middleware-stack/order redesign, not a single-line move: the
task-boundary (`BaseHTTPMiddleware`) layers would need to be removed, and
containment placed or restructured so it actually wraps the bodies of the
middlewares that currently sit outside it, with handler containment
revalidated afterward. That hasn't been done, since no field occurrence has
been observed (no confirmed recurrence as of 2026-07-26, and a one-time
audit of the outer middleware bodies found no `BaseException` sources).

**If this ever fires:** a `BaseException` raised inside an outer middleware
body will still kill the process with `ExitCode 0` the way the pre-fix bug
did, and the atexit `[EXIT-DIAG]` line from `exit_diagnostics.log_atexit()`
(installed process-wide, independent of this middleware) **will still be
logged**. Atexit hooks run on this normal-shutdown path, and only
`os._exit()`/a hard signal would suppress it. What will be **absent** is a
`[EXIT-DIAG]` CRITICAL traceback immediately above that atexit line: the
containment middleware's own critical log only fires when it is the one that
catches the exception, and a `SystemExit`-class exception never reaches
`sys.excepthook` (so `log_uncaught_exception` doesn't fire for it either).
Concretely, this is `exit_diagnostics.py`'s own documented "atexit line, no
exception logged above it" `SystemExit` signature. An outer-middleware
escape produces exactly that pattern in `docker logs`. Symptoms to look for:
an `[EXIT-DIAG]` atexit line with no CRITICAL traceback directly above it, on
a request that passed through `auth_middleware` or another outer
`@app.middleware("http")` function rather than a route handler. Tracked in
bead `enhancedchannelmanager-17v07`; attach any recurrence there so the
raiser can be identified.
