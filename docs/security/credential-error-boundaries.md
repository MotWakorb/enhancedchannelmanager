# Profile and bulk exception boundaries

Fixes: `enhancedchannelmanager-5e3r3`, `enhancedchannelmanager-ej4um`.

Profile-reconcile and sibling-propagation warnings now use the same pattern and
process-lifetime registered-value redaction policy as persistent JSON logs.
`log_utils.redact_log_diagnostic` reuses that value policy and adds the existing
URL-aware obfuscation policy for scoped diagnostics (including unregistered
`?token=` values). Persistence keeps its existing separate policy. Registered
retired/encoded credential spellings remain covered. Unknown unlabelled non-URL
secrets are not guaranteed to be recognized.

The diagnostic sweep of registered values skips spellings shorter than four
characters, the same minimum the debug-bundle literal sweep uses; such a value
is still caught by the structural URL rules but not in free text. The pattern
layer masks JSON and repr'd-dict credential keys, `token` and API-key header
forms, masking the whole value at any length: a quoted value to its matching
unescaped quote and a list to its closing bracket (one level of nesting), but
never past the end of its line, so an unclosed value cannot swallow the
following log lines. The key/value separator may span a line break, so a key
with no value masks the first word of the next line. A secret containing a
literal newline is out of scope. An
escaped-JSON value ends only at its own escaped quote. The scan never
backtracks and stays linear. A
registered credential equal to a channel number or id can still appear as that
number in the unscrubbed numbering guidance, and a non-numeric server number is
rendered there as "an unreadable channel number" (the `concurrentNumberChanges`
payload keeps the value as read). The URL layer matches any scheme (so `rtmp://`, `ftp://` and `redis://`
userinfo is destroyed), bracketed IPv6 authorities, extensionless and timeshift
Xtream Codes paths. Journal-write failures log the scrubbed exception chain and
the scrubbed row, and a Dispatcharr login failure logs only its exception type.

URL query vocabulary and known-credential path rewriting live in the leaf
`credential_sentinel` module, shared by backup and diagnostic obfuscation.
The logging path does not import the backup router to obtain these rules.

`redact_exception` formats and scrubs the exception chain before it is passed as
a normal logging argument. Bulk-job catches must not use
`logger.exception`/raw `exc_info` alongside that argument: doing so
would append the original unsanitized traceback again. The helper fails closed
if formatting or scrubbing fails. Existing file and debug-bundle protections
remain in place; raw ring capture alone is not proof of bundle disclosure.
The low-level Dispatcharr transport boundary retains only method and exception
type, without exception text or traceback, preserving its existing log contract.

Foreign bulk group-creation, operation, outer-run and supervisor errors now use
fixed public messages. Explicitly typed local validation/recovery failures retain
their scrubbed actionable guidance; arbitrary upstream `ValueError` text is not
trusted. Numbering-baseline refusals are local operator guidance and keep
their exact text: a missing `expectedNumber`/`expectedNumbers`, an unreadable
lineup, and a stale baseline (with its `concurrentNumberChanges` payload). The
terminal envelope's per-operation `error` is what the MCP `bulk_commit_channels`
tool prints verbatim. Each operator-safe error class declares whether its message is scrubbed.
Classes whose every message is ECM text plus ids and channel numbers (the
stale, unverifiable and missing-baseline numbering refusals, and a missing
stream id) pass through unscrubbed, so a short registered credential cannot
rewrite the numbers the operator must act on. Classes that interpolate names or
upstream data (a malformed create response, an unresolved group or channel
label, a reorder refusal built from upstream stream lists) stay scrubbed. A
malformed create id is reported only by its type. A `numberingRecovery` entry keeps its exact remaining
step but carries a fixed reason instead of the upstream error text, and the
range read-back warning is scrubbed like the other bulk diagnostics. Entity
IDs/context and the existing accounting/recovery fields remain authoritative. A terminal `completed` job can still carry failed
operations; `failed` represents a supervisor failure. Neither state promises
that no upstream writes landed. Check reported results/current state before
retrying; this patch does not change cancellation, compensation or mutation order.

No authentication or polling-ownership policy changes are included. Existing
normalization/apply exception-source work in PR #1047 remains separate. This is
not a blanket credential-safety claim for every error in these routers or the
entire application. No schema/dependency migration is required.

## Upstream Dispatcharr error details

Fixes: `enhancedchannelmanager-0tdde`, `enhancedchannelmanager-s2ti6`.

`dispatcharr_client.upstream_http_exception` maps a Dispatcharr 4xx to an ECM
status. The full table is in `docs/api.md` under "Dispatcharr errors". Two
cases are about ECM rather than the request, and carry fixed text only:

- A 401 or 403 means Dispatcharr refused ECM's own login, token or API key
  (after the client's one token refresh). It answers **502** with a fixed detail
  pointing at the Dispatcharr connection settings. Nothing from the upstream
  body is relayed, so no token or key can reach the caller.
- A 429 means Dispatcharr is rate-limiting ECM (after the client's bounded
  backoff gave up). It answers **503** with "Dispatcharr is rate-limiting
  requests; try again shortly." and, when Dispatcharr sent a usable
  `Retry-After` (delay-seconds or an HTTP-date), a `Retry-After` of whole
  seconds rounded up and clamped to 300. An unusable value is dropped, never
  relayed.

Every other 4xx answers 400, or 404 for a 404. Its `detail` is never the raw
response body. A DRF-style body keeps
its field names (nested fields as dotted paths, at most three levels) with each
string message scrubbed. Each message is first passed through
`redact_log_diagnostic` on the untouched text, so its key=value rule sees
quoted, escaped and list values before anything rewrites a key. Then whole URLs,
scheme-less and protocol-relative Xtream Codes stream paths (`/live/`,
`/movie/`, `/series/`, `/timeshift/`) and `user:pass@host` userinfo become
`[URL omitted]`, and provider query credentials (`username=`, `password=`,
`token=`, `key=` and similar, quoted or not) are masked. Only the first 800
characters of a message are scanned. Before that cut, registered credential
values are swept over the first 800 characters plus the longest registered
spelling, so a registered value containing separators (`a/b`, a passphrase with
spaces) is replaced whole. Then, when the cut falls inside a token, everything
after the last separator before it is dropped, so an unregistered split token
cannot leave its prefix behind either. Messages are capped at 200 characters and the
detail at 500. The walk examines at most 500 container children in total, and
a body nested too deeply for the JSON parser becomes the generic message.

A field is treated as a credential when any segment of its dotted path, after
lower-casing and mapping `-` to `_`, is a provider query key (`username`,
`user`, `pass`, `pwd`, `auth`, `key`, `sig`, ...), contains `password`,
`passwd`, `secret` or `token`, or ends in `_key` (`x-api-key`, `stream_key`) or
is `apikey`/`api_key`. Such a field relays only DRF's canonical wording such as
"This field is required."; any other message for it becomes "Dispatcharr
rejected this value." Non-string leaves are dropped. HTML, plain text, empty
bodies and shapes with nothing safe left become a fixed message per status, for
example "Dispatcharr rejected the request (HTTP 400).". `upstream_error_detail`
gives other surfaces (the channel-group restore warnings, the EPG grid
passthrough, stored task and restore errors) the same mapping, but always
starts with the fixed sentence, so the stored text keeps the HTTP status; a
safe message follows after a colon, as in "Dispatcharr rejected the request
(HTTP 400): name: This field is required." (`enhancedchannelmanager-rd8k1`).
That sentence names the upstream only from ECM's own code: Dispatcharr for a
request the Dispatcharr client sent (it tags every request) or one of its
hand-built `"<thing> failed: <status> - <body>"` errors, "The ACME certificate
authority" for an ACME refusal, and "The remote server" for anything else.
Text from the error never becomes the name. The "rejected by Dispatcharr" warnings at each
caller, and the channel-group delete failure warnings, log the exception
through `redact_log_diagnostic`.

Known limits, not covered by the structural rules: percent-encoded or
otherwise encoded credentials (`password%3D...`, a base64 blob), Unicode
lookalike characters in keys or separators, the short Xtream Codes form
`host/<user>/<pass>/<id>` with no `/live/`-style segment, and an unlabelled
secret in free text that was never registered with the process scrubber.

## Pipeline execution errors and preview 500 details

Fixes: `enhancedchannelmanager-bvv0m`.

The pipeline executor no longer stores `str(e)` as a failed action's `error`.
That text was `"Channel creation failed: 400 - <raw Dispatcharr body>"` for a
create, or httpx `raise_for_status` text naming the internal Dispatcharr URL,
and it flowed into `failed_actions`, the persisted `execution_log`, the
`error_message` summary and the Event Sync cleanup `error`. Each failure now
goes through `_action_error`: an exception carrying a Dispatcharr status gets
the `upstream_error_detail` mapping above, for example "Dispatcharr rejected
the channel: name: This field is required." or "Failed to delete channel 5:
Dispatcharr returned an error (HTTP 500)."; anything else gets a fixed
"<what failed>; see the server log for details.". The exception is logged
through `redact_log_diagnostic`. Two local failures keep their text: an
operator's `set_variable` regex that fails to compile, and ECM's own
normalization engine failing.

Rows written before this fix are scrubbed on read, not rewritten.
`ChannelPipelineExecution.to_dict` and `GET /executions/{id}?include_log=true`
pass `error_message`, every string under an `error` value (string, dict or
list), every string in any entry's `details` list, and the `description` of
each failed entry in the execution log, dry-run results and Event Sync
summary, through `dispatcharr_client.scrub_upstream_error_text`. The API
handlers scrub inline when the response holds at most 2,000 such strings and
200,000 characters (at most about 35 ms), and through `run_cpu_bound` above
that: 500 entries holding 16,000 characters of HTML each took about 0.5 to
0.7 s. Small responses stay inline because a thread hop lets other loop work
finish first; an execution poll that hopped answered only after a short
pipeline evaluation had completed. Every string takes the full scrub,
on read and when a failed run's `error_message` is written; there is no
pre-filter, because a second list of trigger patterns drifts from the mask
rules (one missed bare IPv4 and AWS key ids). Input over 16,000 characters is cut first, after the
registered-value sweep and at a token boundary, so a later shortening cannot
pull a cut secret prefix into the output. That function replaces
an embedded `"failed: <status> - <JSON body>"` with `"failed: "` and the
safe detail `upstream_error_detail` gives for that error: the fixed sentence
naming the upstream and the HTTP status, then the body's safe message. The
upstream is named from the fixed client-error prefix right before `failed:`,
otherwise "The remote server" (bead 6qem7; until then the status was dropped
and every upstream was called Dispatcharr). httpx status text becomes the
fixed per-status sentence for "The remote server", since it names no
upstream ECM can trust. Then it applies the detail scrub
(URLs dropped, credentials masked), keeping line breaks and bounding the text
to 4000 characters. A body cut short by the old summary bound is left to that
scrub. Already-safe text passes through unchanged. Direct database readers
and the stored row still see the original text. A run that fails outright
now stores `"<ExceptionType>: <text>"` built the same way at write time.

The read-only preview endpoints (`GET /api/channel-merges/candidates`,
`POST /api/channel-merges`, the fuzzy preview and the Event Sync preview)
raised `HTTPException(500, detail=str(e))`. The app-level handler already
answered HTTP clients with "Internal server error", but the detail was still
consumed in process (the debug bundle records a failed Event Sync fetch as
`"<type>: <exception>"`). Each now raises a fixed detail and logs the scrubbed
exception. `routers/dummy_epg.py` is handled separately, below.

## Dummy EPG route details

Fixes: `enhancedchannelmanager-gkq8x`.

Every `routers/dummy_epg.py` handler raised `HTTPException(500,
detail=str(e))`. The XMLTV routes fetch channels from Dispatcharr, so that
text was httpx output naming the internal Dispatcharr URL; a database error
quotes profile content. Each of the twelve routes now raises a fixed detail
such as "Failed to list dummy EPG profiles." or "Failed to generate the dummy
EPG XMLTV for profile 3." and logs the exception through
`redact_log_diagnostic` (the YAML export was already fixed by
`enhancedchannelmanager-zmcuc`). The best-effort warnings (EPG source
cleanup on delete, stream-name resolution, the group lookups for YAML export
and import, an import refused by the YAML limits) log the same way.

Two operator-caused local failures keep their text, scrubbed by
`redact_log_diagnostic`: an import whose YAML does not parse answers 400
"Invalid YAML: <problem> (line L, column C)" (the parser's quoted snippet was
dropped by `enhancedchannelmanager-f88y3.5`; see "Channel Pipeline router"
below), and a preview whose
`event_timezone` is unknown now answers 400 "Unknown timezone: '<zone>'"
instead of a masked 500.

## Channels router logs

Fixes: `enhancedchannelmanager-3hob5`.

After #1050 and #1047, `routers/channels.py` still had 23 `logger.exception`
calls and 16 log lines passing a bare exception, outside the normalization,
single create, single PATCH and bulk-commit paths. Each `logger.exception`
became `logger.error(..., redact_exception(e))`: the traceback and its cause
chain stay in the log, scrubbed, and no raw `exc_info` is attached. Each bare
exception became `redact_log_diagnostic(str(e))`. The sites are the journal
flush on exit, the channel list, the logo routes (list, fetch, create,
upload, update, delete, existing-logo search), CSV export, import and
preview, number assignment and its renames, clearing `auto_created`, the
single-channel fetch, streams and normalize-preview, merge and bulk merge,
delete, the stream add, remove and reorder routes, and find-duplicates. No
response text changed. An AST guard in the test fails on any
`logger.exception`, `exc_info`, or bare or `str()`-wrapped exception variable
passed to a `logger` call in that module.

The clear-`auto_created` response no longer returns each failed channel's
`error` as `str(update_err)` (`enhancedchannelmanager-f88y3.1`). A
Dispatcharr status gets the `upstream_error_detail` mapping, for example
"Failed to clear auto_created flag: Dispatcharr returned an error (HTTP
500).", and anything else "Failed to clear auto_created flag; see the server
log for details."; the log line keeps the scrubbed chain through
`redact_exception`. The other `str(e)` uses left in the module are the CSV
import's missing-column refusal and the PATCH channel-number refusal (both
fixed ECM text) and substring checks that never reach a response.

## Engine-level pipeline errors, run warnings and rollback/restore

Fixes: `enhancedchannelmanager-xaydx`.

The engine writes its own execution-log entries and failed actions outside
the executor, and these stored `str(e)` until this fix. Each now goes through
`channel_pipeline_engine._engine_error`, the executor's `_action_error`
mapping logged through the engine's logger: a Dispatcharr status gives the
`upstream_error_detail` text, anything else a fixed
`"<what failed>; see the server log for details."`. The sites are the group
sort, the rule renumber, the renumber after orphan cleanup, the dummy EPG
profile-group update, XMLTV regeneration (whose log keeps the traceback,
scrubbed by `redact_exception`), EPG source refresh, the EPG data reload,
the per-account M3U stream fetch, and four Event Sync run warnings: the
pre-run provider refresh, the pre-flight check, the secondary stream fetch
and the review enqueue. A warning reads, for example, "event_sync rule 'X':
pre-run provider refresh failed: Dispatcharr returned an error (HTTP 500).
The run proceeded against current data (best-effort)."

The rollback and restore responses no longer return `str(e)`. A failed
rollback or restore answers "Rollback failed: ..." or "Restore failed: ..."
with the same mapping; the router returns that as a 400 detail, which the
global 500 handler does not mask. Each `failed_channels[].error` in a partial
restore reads, for example, "Failed to restore channel 11: Dispatcharr could
not find the requested item (HTTP 404)."

Run `warnings` are scrubbed on read: `models.scrub_execution_log_errors`
passes every string under a `warnings` value except a warning's `type`
through the same read scrub, and `scrub_execution_payloads` applies it to the
execution's top-level `warnings`. Two local failures still keep their text,
as in the executor: ECM's own normalization engine failing to start or to
normalize a required-provider cohort name. Since
`enhancedchannelmanager-f88y3.2` that text is passed through
`redact_log_diagnostic` before it is stored as a required-provider block's
`normalization_error` and in the matching execution-log description.

## Engine logs and the pipeline YAML import

Fixes: `enhancedchannelmanager-f88y3.2`.

`channel_pipeline_engine.py` still logged raw exceptions to the console and
ring buffer (the persistent file was already covered by hbdsf): two
`logger.exception` calls passing `e` (loading existing channels and groups,
syncing managed channel IDs), the rollback and restore of a created or
modified entity, the merge-journal flush during cleanup, and thirty other
log lines passing a bare exception (resolution parsing, stream probes, auto-sync groups, stream
reorder, Smart Sort metadata, normalization setup, channel profiles, EPG
data and sources, sort regex compile, Event Sync lookups, the pre-run
snapshot, the surgical unmerge, renumber and rename). The 3hob5 pattern
applies: `logger.error(..., redact_exception(e))` where a traceback was kept,
`redact_log_diagnostic(str(e))` otherwise. The AST guard from the channels
router test also runs against the engine
(`backend/tests/security/test_engine_log_redaction.py`).

`POST /api/auto-creation/import/yaml` answered 400 "Invalid YAML: <parser
message>" with the parser's quoted snippet raw. Scrubbing that text is not
enough: PyYAML cuts the snippet with `" ... "`, which splits a URL so the URL
rules no longer match, and the start of an Xtream Codes user or password
survived. The detail is now "Invalid YAML: <problem> (line L, column C)",
built only from the parser's `problem` (scrubbed by `redact_log_diagnostic`)
and its 1-based `problem_mark`, with no snippet or context text.

## Channel Pipeline router

Fixes: `enhancedchannelmanager-f88y3.5`.

What f88y3.2 left in `routers/channel_pipeline.py` is closed. Its log calls
follow the 3hob5 pattern (no `logger.exception`, no bare exception argument).
The bundle analyzer's three 400 details are now fixed or position-only:
"Failed to read the uploaded file.", "Uploaded file is not a valid tar.gz
archive." and "rules.yaml is not valid YAML: <problem> (line L, column C)".
The debug bundle's job `error` and its `error` members
(`event_sync_matching.json`, `m3u_group_settings.json`,
`channel_profiles.json`, `channel_groups_diagnostic.json`) are built by
`_safe_failure_message`: the exception type plus `upstream_error_detail` or
`scrub_upstream_error_text`, never the raw text. The position-only YAML detail
moved to `yaml_safety.yaml_error_detail`, and the dummy EPG import uses it
too, so its snippet is gone as well.

Two AST guards in `backend/tests/security/test_channel_pipeline_router_log_redaction.py`
cover the whole router: the shared 3hob5 log guard, and a sibling that finds
exception text interpolated outside a redaction call (`f"...{e}"`, `str(e)`).
A site may echo an exception ECM raised itself with fixed, credential-free
text only when its line carries `# local-exception-text: <reason>`; four do
(plan-store refusals, two id-only drift messages, the YAML date-field
errors).

The tag and normalization imports (`routers/tags.py`,
`routers/normalization.py`) answered an unparseable body with
`f"Invalid YAML: {e}"`, the quoted snippet included. They now use
`yaml_safety.yaml_error_detail` too, pinned by
`backend/tests/security/test_import_yaml_error_position_only.py`, and so do
the legacy YAML backup routes `POST /api/backup/validate` and
`POST /api/backup/restore-yaml` (security review F2,
`backend/tests/security/test_backup_yaml_error_position_only.py`).

The position-only detail still echoes YAML tag and alias names from the
upload back to the uploader when the parser's problem names them (an unknown
tag, an undefined alias); URL-shaped tags pass through the URL rules, but a
local tag, an alias or a `%TAG` prefix is returned as written.

A failed compensation write in the pipeline replay
(`services/pipeline_write_plan.py`) used to put `f"{method}: {exc}"` into
`compensation_errors`, which reaches the `POST /run/commit` 424 body, the
execution log and the snapshot evidence; an httpx error names its URL. Each
entry is now the method plus `upstream_error_detail` or
`scrub_upstream_error_text`, and the chain is logged through
`redact_exception` (review F3,
`backend/tests/integration/test_f88y3_5_compensation_error_redaction.py`).
The tag and normalization import handlers' final `logger.exception` and
`detail=str(e)` are now `redact_exception` and a fixed detail (review F6).

Both guards share `backend/tests/security/_exception_text_ast.py` (review
F4). Beyond `str()`/`repr()` and f-strings they recognise `"%s" % e`,
`"{}".format(e)`, `e.args`, `e.__cause__` / `__context__`, a name re-bound
from `e` anywhere in the same function, `detail=e`, `traceback.format_*`, and
`log`, `logging` and `self.logger` receivers, each with a bite test. Not
recognised: an exception passed whole to a helper (`errors.append(e)`).

The text guard also covers `routers/backup.py` (bead
`enhancedchannelmanager-f88y3.11`,
`backend/tests/security/test_f88y3_11_backup_exception_text.py`). It found 23
sites. The nine `BackupScrubError` messages in the journal.db scrub no longer
embed the sqlite error; it rides on `__cause__` only. `GET /api/backup/create`
and `POST /api/backup/save` log the scrubbed chain instead of
`logger.exception` and raise a fixed detail. The legacy YAML restore's seven
per-item delete and create warnings use `_restore_warning_reason`
(`upstream_error_detail`, else fixed text). When the Dispatcharr client cannot
be built at all, the export's top-level `_warning` is fixed text. Each
per-section stub from a failed fetch (`_degraded_section`) carries the upstream
status and a scrubbed body, or "check server logs for details", and its
callers log the scrubbed chain. That stub is written into the export, and the
credential-carrying artifact skips the URL scrub, so its text has to be safe
before it is written. The legacy manifest parse error and the restore-rollback
error list are fixed text. Two `detail=str(e)` sites keep their text under a
`# local-exception-text:` marker, because their exceptions carry only ECM's
own fixed messages (`UnsupportedBackupVersionError`,
`BackupNotRestorableError`).

The per-section stub was missed by the first pass, because inside the helper
the exception is a parameter, not an `except` name. The shared guard now
follows an exception into a function defined in the same module (its parameter
counts as exception text, to a fixed point), and `Module.unsafe_handoffs`
reports any other call that receives an exception whole, unless it is a
redactor, a logger, a type inspection or a same-module function. Each such
call needs `# exception-handoff: <reason>`. In `routers/backup.py` three do;
all are `BackupNotRestorableError`, which reads only a limit or a type name.
The handoff check runs on `routers/backup.py` only so far.

The 3hob5 LOG guard now runs over this router too (bead
`enhancedchannelmanager-f88y3.12`,
`backend/tests/security/test_f88y3_12_backup_log_redaction.py`). It reported
51 hits across 46 log calls: 40 calls passing a bare exception argument
(sqlite errors from the journal.db scrub, the alert-method and account
capture, merge and carry-over, and OS errors from temp and snapshot handling)
and six `logger.exception` calls, five of which also passed the exception
bare. The 40 now log `redact_exception_text(e)` and the six
`logger.error(..., redact_exception(e))`. No log line needed an exemption.

`redact_exception_text` (in `log_utils`) is the message-only counterpart of
`redact_exception`. Prefer it to `redact_log_diagnostic(str(e))`: there
`str(e)` runs before the redactor's own `try`, so an exception whose
`__str__` raises escapes the `except` block that was logging it. The helper
falls back to `<TypeName> (message unavailable)`.

The shared log guard also flags an exception passed as the message itself
(`logger.error(e)`, `logger.error(msg=e)`), not only as a later argument.

## Persistent log credential URLs

Fixes: `enhancedchannelmanager-hbdsf`.

A line that is not scrubbed at its own log site reaches `ecm.log` through
`log_utils._redact_persistent_string` alone. That ran `redact_secrets` and
the registered-value sweep, so an unregistered credential survived in an
Xtream Codes path (`/live/<user>/<pass>/1.ts`, `/<user>/<pass>/123`,
timeshift), in userinfo of any scheme (`redis://u:p@`, `ftp://u:p@`), under
a query name `redact_secrets` does not know (`username=`, `user=`, `pass=`,
`pwd=`, `u=`, `p=`), and behind a bracketed IPv6 host. Between those two
steps it now runs `obfuscate.redact_text_url_credentials`, which applies the
debug-bundle obfuscation's own credential rules to every URL `_URL_RE`
matches: userinfo becomes `***REDACTED***@`, `_redact_xc_path_shape` blanks
the path pair, and `_redact_query_credentials` masks credential-named
values. The host, port, rest of the path and fragment are kept, so a log
line still names the server, and a URL with no credential is written
byte-identical. The rules are called, not copied: a test replaces them and
sees the file output change.

`u` and `p` are masked by name on this path only. In the shared
`URL_CREDENTIAL_QUERY_KEYS` vocabulary they would mark every `?p=<page>` URL
as credential-bearing for backup detection, so a logged pagination `p=` is
masked in `ecm.log` but nowhere else. `redact_secrets` is unchanged:
cloud-upload messages call it directly, and the Xtream Codes rule would
rewrite an object path shaped like `<dir>/<dir>/<digits>.zip`. The same
rule can blank two segments of any other logged URL ending in that shape.
Because `redact_log_diagnostic` calls `_redact_persistent_string`, the
diagnostic path gains the `u`/`p` masking too. Not covered: a scheme-less
path (`host:8080/live/<user>/<pass>/1.ts` with no `http://`) and an encoded
credential.

## Verification

`backend/tests/security/test_pipeline_execution_error_redaction.py` drives
the real `DispatcharrClient` over `httpx.MockTransport` to produce the
production exception shapes, runs the real engine and executor, and checks
`failed_actions`, the persisted row and the executions API, plus each
converted 500 site and a pre-existing raw row read through the API.
`backend/tests/security/test_engine_execution_log_redaction.py` drives the
engine's group sort, XMLTV regeneration, Event Sync pre-refresh, rollback
and restore with the same real-client exceptions, guards the engine source
against `str(e)` in stored text, and reads raw run warnings back through
`to_dict` and the executions API.
`backend/tests/security/test_dummy_epg_error_details.py` reads each dummy EPG
route's own detail from an app without the 500-masking handler, with a
real-client httpx error for the XMLTV routes.
`backend/tests/security/test_channels_router_log_redaction.py` drives a
route per channels-router site family with an exception chain carrying a
registered and an unregistered credential in the exception and its cause.
`backend/tests/security/test_persistent_log_credential_urls.py` checks every
credential shape above through the persistent record scrub and the real file
handler, plain URLs (including a cloud object path) for byte identity, that
the file path drops at least what the bundle obfuscation drops, and that
`redact_secrets` leaves a cloud object path alone.

`backend/tests/security/test_credential_error_boundaries.py` crosses ASGI save,
real profile service, bulk POST/background/terminal GET, real console/ring/file
handlers, and a private loopback HTTPX/httpcore/h11 malformed-header path.
Synthetic sentinels only; no production credentials or destination mutations.
The original 20 HTTP/log regression cases were confirmed failing before the
fix. Tests assert sanitized diagnostics are actually emitted and retain
degraded/partial outcomes, failed IDs and successful-neighbor accounting.
`backend/tests/unit/test_credential_redaction_dependencies.py` additionally
checks cold-process URL scrubbing without router imports and shared-rule identity.

This is API/service/transport integration verification, not a browser screenshot,
live production test, release or proof of deployed remediation. Deployment
requires the usual reviewed integration/build; historical logs are not rewritten
by this change. If a real credential was already logged, an operator should
rotate it and handle retained logs according to their access/retention policy.
