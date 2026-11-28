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

Fixes: `enhancedchannelmanager-0tdde`.

`dispatcharr_client.upstream_http_exception` maps a Dispatcharr 4xx to an ECM
400 or 404. Its `detail` is never the raw response body. A DRF-style body keeps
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
passthrough) the same mapping. The "rejected by Dispatcharr" warnings at each
caller, and the channel-group delete failure warnings, log the exception
through `redact_log_diagnostic`.

Known limits, not covered by the structural rules: percent-encoded or
otherwise encoded credentials (`password%3D...`, a base64 blob), Unicode
lookalike characters in keys or separators, the short Xtream Codes form
`host/<user>/<pass>/<id>` with no `/live/`-style segment, and an unlabelled
secret in free text that was never registered with the process scrubber.

## Verification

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
