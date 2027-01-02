# ECM API Reference

Interactive API documentation is available at `/api/docs` (Swagger UI) and `/api/redoc` (ReDoc). `/swagger` also redirects to `/api/docs` for convenience.

All API endpoints require JWT Bearer token authentication. To authenticate in the Swagger UI:

1. Call `POST /api/auth/login` with `{"username": "...", "password": "..."}`
2. Copy the `access_token` from the response
3. Click the **Authorize** button in the Swagger UI and enter the token

## Request body size limits

Every request body has a size limit, enforced before ECM reads or parses the body. A request over its route's limit gets **413** with `Connection: close` and this body:

```json
{"detail": "Request body too large (limit 33554432 bytes)", "max_bytes": 33554432}
```

When the request declares a `Content-Length` above the limit, ECM refuses it without reading any of the body, and the route handler never runs. When the body has no `Content-Length` (chunked or streamed), ECM counts bytes as they arrive and refuses as soon as the count passes the limit, reading at most one transport chunk beyond it, and removes whatever it had written of the upload. On a non-exempt path with authentication enabled, an unauthenticated request still gets the auth middleware's **401** first.

On the upload routes below, the route's own permission check also runs before any of the body is read (build 0.18.2-0259, bead `enhancedchannelmanager-73cht`). A signed-in user who is not an admin gets **403** without the server receiving the file, and `POST /api/backup/restore-initial` refuses on an instance that already has an operator account the same way. Then, before reading, ECM checks the volume the upload will be written to has room for the declared `Content-Length` plus 64 MiB, and answers **507** if it doesn't:

- the three restore routes write the file straight to `/config/dbas/restore_uploads/`, so `/config` is checked, and the upload never goes to the temp directory;
- every other upload route writes a file part over 1 MiB to the system temp directory (`/tmp` unless `TMPDIR` is set) while it is parsed, so for a body over 1 MiB that volume is checked.

An upload request that has no file part where the route expects one gets **422**, as before.

| Route | Limit |
|-|-|
| `POST /api/backup/restore`, `/api/backup/restore-initial`, `/api/backup/restore-dbas` | 2 GiB + 1 MiB |
| `POST /api/backup/validate`, `/api/backup/restore-yaml` | 128 MiB + 1 MiB |
| `POST /api/channel-pipeline/rules/analyze/from-bundle` (and the `/api/auto-creation` alias) | 128 MiB + 1 MiB |
| `POST /api/channels/logos/upload` | 50 MiB + 1 MiB |
| `POST /api/m3u/upload` | 512 MiB |
| `POST /api/channels/import-csv`, `/api/tls/upload-cert` | 32 MiB (the default; neither has a cap of its own) |
| `POST /api/session-start` | 4 KiB |
| Every other route that answers without authentication (`/api/auth/login`, `/api/auth/setup`, `/api/auth/forgot-password` and the rest of the auth-exempt set) | 64 KiB |
| Every other route | 32 MiB |

The extra 1 MiB on an upload route allows for multipart framing. The file inside the body is still held to the handler's own cap (for example, 128 MiB for a YAML export), which answers with its own 413 detail. Handlers with smaller caps of their own, such as `POST /api/client-errors` (8 KiB) and `POST /api/session-start` (256 bytes), keep them.

## Dispatcharr errors

The channel, channel group, channel profile, EPG and M3U routes that forward a request to Dispatcharr map its rejection through one shared policy, `upstream_http_exception` in `backend/dispatcharr_client.py`:

| Dispatcharr answered | ECM answers | `detail` |
|-|-|-|
| 400, 409, 422 or any other 4xx not listed below | **400** | Dispatcharr's own reason, made safe: field names with scrubbed messages, or a fixed message such as "Dispatcharr rejected the request (HTTP 400)." |
| 404 | **404** | The same safe mapping, for example "Not found." |
| 401 or 403 | **502** | Fixed: "Dispatcharr rejected ECM's login. Check the Dispatcharr connection settings." (401) or "Dispatcharr refused ECM's access (HTTP 403). Check the Dispatcharr connection settings and that the Dispatcharr account ECM uses is allowed to do this." (403). The request was fine; ECM's Dispatcharr credentials were not. |
| 429 | **503**, plus `Retry-After` when Dispatcharr sent a usable one | Fixed: "Dispatcharr is rate-limiting requests; try again shortly." `Retry-After` is whole seconds, rounded up, at most 300. |
| 5xx, or no answer at all | **500** | "Internal server error" |

ECM's Dispatcharr client has already retried by the time these are returned: a 401 gets one token refresh and re-issue, and a 429 gets a bounded backoff honouring `Retry-After`. So a 502 or 503 here means that retry failed too. A channel-group delete that fails after moving or deleting some of the group's channels uses the same status but its own detail (naming what already happened), and does not carry `Retry-After`.

## Who may write

When authentication is on, a write that changes something every user shares is admin-only (policy of 2026-12-25; beads `enhancedchannelmanager-69z37`, `-suwcv`, `-vrjwg`, `-5k016`). An anonymous caller gets `401`. A signed-in non-admin gets `403`, and for the routes below the `detail` names what was refused, for example `"Only an administrator can change channel groups. Nothing was changed. Ask an ECM administrator to do it."` Beads vrjwg and 5k016 added the gate to:

| Routes | Refusal names |
|-|-|
| `POST /api/channel-groups`, `PATCH` and `DELETE /api/channel-groups/{id}`, `DELETE /api/channel-groups/orphaned`, `POST /api/channel-groups/{id}/restore`, `POST /api/channel-groups/{id}/claim-custom` and `/release-custom`, `POST /api/channel-groups/order` and `/order/reset` | change channel groups |
| `PUT /api/channel-groups/stream-warning-exclusions` | change which channel groups the channels-without-streams warning skips |
| `PATCH /api/channel-health-visibility/settings` | change the auto-hide settings for channels whose streams fail probes |
| `POST /api/channel-health-visibility/channels/{id}/show` | show a channel ECM auto-hid |
| `POST /api/channel-profiles`, `PATCH` and `DELETE /api/channel-profiles/{id}`, `PATCH /api/channel-profiles/{id}/channels/bulk-update` and `/channels/{channel_id}`, and the same two under `/api/created-channel-profiles` | change channel profiles |
| `POST /api/stream-profiles` | create stream profiles |
| `POST /api/epg/sources`, `PATCH` and `DELETE /api/epg/sources/{id}` | change EPG sources |
| `POST /api/epg/sources/{id}/refresh`, `POST /api/epg/import` | refresh or import EPG data |
| `POST` and `DELETE /api/epg/sources/{id}/sd-lineups`, `POST /api/epg/sources/{id}/sd-lineups/search` | manage Schedules Direct lineups |
| `POST /api/epg/channels/{id}/link` | link channels to EPG data |
| `POST /api/stream-stats/struck-out/remove` | remove struck-out streams from channels |
| `POST /api/stream-stats/clear`, `POST /api/stream-stats/clear-all` | clear stream probe results |
| `POST /api/stats/channels/{id}/stop` / `stop-client` | stop a playing channel / disconnect a viewer |
| `POST /api/stats/channels/{id}/next-stream` / `switch-stream` | switch a playing channel's stream |
| `PATCH /api/tasks/{id}`, `POST /api/tasks/{id}/schedules`, `PATCH` and `DELETE /api/tasks/{id}/schedules/{schedule_id}` | change scheduled tasks |
| `POST /api/tasks/{id}/run`, `POST /api/tasks/{id}/cancel` | run or cancel scheduled tasks |
| `POST /api/stream-stats/probe/all`, `/probe/bulk`, `/probe/{stream_id}` | probe streams |
| `POST /api/stream-stats/probe/cancel`, `/pause`, `/resume`, `/reset` | cancel, pause, resume or reset a stream probe |
| `POST /api/stream-stats/dismiss` | dismiss stream probe failures |
| `POST /api/stats/popularity/calculate` | recalculate channel popularity |
| `POST /api/cache/invalidate` | clear ECM's cached data |
| `POST /api/notifications` | add notifications |
| `DELETE /api/notifications`, `DELETE /api/notifications/{id}`, `DELETE /api/notifications/by-source` | delete notifications |
| `PATCH /api/notifications/{id}`, `PATCH /api/notifications/mark-all-read` | mark notifications read or unread |

The MCP key passes these gates; which routes it reaches is still decided by its capability matrix, so no MCP tool lost access. Reads stay open to every signed-in user. With `require_auth` false nothing changes. Still open to every signed-in user: their own password, profile, identities and session. Notification read state is stored once for the install, not per user, which is why marking a notification read is admin-only too. `docs/auth_middleware.md` describes the inventory that pins every write route's role.

## Channels

| Endpoint | Description |
|-|-|
| `GET /api/channels` | List channels (paginated, searchable, filterable) |
| `POST /api/channels` | Create channel |
| `GET /api/channels/{id}` | Get channel details |
| `GET /api/channels/{id}/streams` | Get streams for a channel |
| `PATCH /api/channels/{id}` | Update channel. A body that sets `channel_number` must carry `expectedNumber`; see [below](#patch-apichannelsid-expectednumber) |
| `DELETE /api/channels/{id}` | Delete channel |
| `POST /api/channels/{id}/add-stream` | Add stream to channel |
| `POST /api/channels/{id}/add-streams` | Add multiple streams to a channel in one Dispatcharr roundtrip (dedup, order preserved) |
| `POST /api/channels/{id}/remove-stream` | Remove stream from channel |
| `POST /api/channels/{id}/reorder-streams` | Reorder channel streams |
| `POST /api/channels/assign-numbers` | Bulk assign channel numbers |
| `POST /api/channels/bulk-commit` | Batch multiple channel operations in one request |
| `POST /api/channels/merge` | Merge duplicate channels |
| `POST /api/channels/bulk-merge` | Merge several groups of duplicate channels in one request |
| `POST /api/channels/clear-auto-created` | Clear auto-created flag from channels. Each `failed_channels[].error` is operator-safe text, never the raw exception: for example "Failed to clear auto_created flag: Dispatcharr returned an error (HTTP 500)." |
| `GET /api/channels/csv-template` | Download CSV template for channel import |
| `GET /api/channels/export-csv` | Export all channels to CSV |
| `POST /api/channels/import-csv` | Import channels from CSV file |
| `POST /api/channels/preview-csv` | Preview and validate CSV before import |

### `POST /api/channels`: the `normalization` disclosure block

`normalize` (bool, default `false`) asks ECM to run the channel name through the normalization rule set before creating the channel. When normalization is requested, the `200` body carries a `normalization` object alongside the Dispatcharr channel fields:

```json
{
  "id": 412,
  "name": "CNN",
  "normalization": {
    "requested": true,
    "applied": true,
    "nameApplied": "CNN",
    "error": null
  }
}
```

| Field | Type | Meaning |
|-|-|-|
| `requested` | bool | Always `true` when the block is present |
| `applied` | bool | `false` means the engine did not run and the channel carries the raw name |
| `nameApplied` | str | The name the channel was actually created with |
| `error` | str \| null | The engine failure, when `applied` is `false` |

**A failed normalization does not fail the create.** The channel is created under the raw name and the call still returns `200`, which is exactly why the block exists: without it the response was observationally identical to `normalize: false`, so a caller that asked for normalization and silently did not get it had no way to find out (bead `enhancedchannelmanager-e9e5o`).

Two properties this contract is built on, both of which callers can rely on:

- **The block is present when and only when `normalize` was requested.** A caller that never sends `normalize` gets a byte-identical response body to the one it got before this field existed. Nothing to migrate.
- **Detection is a positive signal, not a missing key.** Branch on `applied === false`, not on the presence or absence of `normalization`. Probing for absence conflates "normalization succeeded" with "I never asked".

The MCP `create_channel` tool renders the failure as a `WARNING:` line naming the error and the name the channel was created with.

### `POST /api/channels/{id}/add-streams`

Bulk variant of `/add-stream`: fetches the channel once, appends every requested stream that isn't already on it (in request order), and PUTs once. That's one Dispatcharr roundtrip total, regardless of batch size. The MCP `bulk_add_streams_to_channel` tool calls this instead of looping the single-add endpoint, which timed out on slow hardware for batches of ~10 streams (bd-02xjj / GH #223).

**Request body:**

```json
{ "stream_ids": [101, 102, 103] }
```

**Response: `200 OK`**

```json
{
  "channel": { "id": 12, "name": "ESPN", "streams": [5, 101, 102, 103] },
  "added": [101, 102, 103],
  "skipped": [],
  "total_streams": 4,
  "journalRowsUnwritten": 0
}
```

`added` are the IDs actually appended; `skipped` are IDs already present on the channel. When every requested stream was already present, `channel` is the unmodified channel, `added` is `[]`, and no Dispatcharr write is performed. `journalRowsUnwritten` is present on both exits, including that no-op one, where it is `0` because no row was owed. See [`journalRowsUnwritten`](#journalrowsunwritten-the-write-landed-the-audit-trail-did-not).

### `POST /api/channels/bulk-commit`: operation schema

`operations` is a list of discriminated objects; the `type` string selects the shape. Unknown types or missing/mistyped fields return `422 Unprocessable Entity` with FastAPI's standard `detail` list: each entry's `loc` is `["body", "operations", <index>, "<field>"]`, so the response pinpoints the bad operation and field (the MCP `bulk_commit_channels` tool now surfaces this `detail` rather than a bare "HTTP 422", per bd-mjtxn / GH #224).

| `type` | Fields | Notes |
|-|-|-|
| `createChannel` | `tempId` (int, strictly negative), `name` (str), `channelNumber` (float, opt), `groupId` (int, opt), `newGroupName` (str, opt), `logoId` (int, opt), `logoUrl` (str, opt), `tvgId` (str, opt), `tvcGuideStationId` (str, opt), `normalize` (bool, default `false`), `expectedStreamIds` (list[int], opt, nonempty, all `> 0`, no duplicates) | `tempId` must be unique across the request and is echoed back in `tempIdMap` → real id. Zero and positive values return `422`; a create can never alias an existing channel. Use `groupId` for an existing group or `newGroupName` to reference a group created in `groupsToCreate`. When `expectedStreamIds` is present, every listed stream must remain in the create's final stream state; an add followed by a remove, or a reorder that omits one, refuses the whole request before any group or channel mutation even when `continueOnError` is true. Omit the field for an intentionally streamless create. |
| `updateChannel` | `channelId` (int), `data` (dict), `acknowledgedDuplicate` (obj, opt), `expectedNumber` (obj, **required when `data` sets `channel_number` on an existing channel**) | `data` is an **unvalidated field bag** forwarded to Dispatcharr wholesale. See [The `data` field bag](#the-data-field-bag-is-unvalidated). A negative `channelId` must target an earlier create in the same request. See [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel). |
| `deleteChannel` | `channelId` (int), `withGroupId` (int, opt) | A negative `channelId` must target an earlier create in the same request. `withGroupId` names the channel group whose deletion is the only reason to delete this channel. When an M3U account is associated with that group, ECM would only hide the group, so the whole request is refused before anything is written, whatever `continueOnError` says (validation issue `group_delete_would_hide`). The association is checked again once per group per request, right before that group's first tagged delete is executed, so an association that appears before the server starts deleting that group's channels is caught. One that appears mid-deletion, or between the requests of a split Apply, is not caught, the same as `DELETE /api/channel-groups/{id}?delete_channels=true`. Checks apply only to a `channelId` of 0 or more; a temp channel's delete is not checked. Omit it for a channel deleted for its own sake. |
| `addStreamToChannel` | `channelId` (int), `streamId` (int) | `channelId` may be a negative temp id from a `createChannel` in the same request. The create must precede the assignment. If the create fails or returns no usable id, the assignment fails without querying Dispatcharr with the negative id; its error retains the submitted temp id and uses the intended create name when available. Stream existence is validated for both real and temp channel ids. |
| `removeStreamFromChannel` | `channelId` (int), `streamId` (int) | A negative `channelId` must target an earlier create in the same request. |
| `reorderChannelStreams` | `channelId` (int), `streamIds` (list[int]) | New stream order; first = highest priority. The list must be a permutation of the channel's simulated stream state at this operation's actual position. An invalid reorder rejects the whole request before mutation. |
| `bulkAssignChannelNumbers` | `channelIds` (list[int]), `startingNumber` (float, opt), `expectedNumbers` (map of channel id to number or `null`, **required for every non-negative id in `channelIds`**) | See [Range assignment defaults](#range-assignment-defaults) for what an omitted `startingNumber`, an explicit `0`, and an empty `channelIds` each do. Every negative id in this list must target an earlier create in the same request, and may not appear in `expectedNumbers`. See [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel). |
| `createGroup` | `name` (str) | Group name → real id appears in `groupIdMap`. |
| `deleteChannelGroup` | `groupId` (int) | |
| `renameChannelGroup` | `groupId` (int), `newName` (str) | |
| `setProfileMembership` | `profileId` (int, `> 0`), `channelId` (int), `enabled` (bool) | All three required, no defaults. A negative `channelId` must target an earlier create in the same request. A `profileId` that names no profile is an `invalid_operation` validation issue at **error** severity. |
| `restoreChannelGroup` | `groupId` (int, `> 0`) | Un-hides a group ECM is hiding. A group that is **not** hidden is a **warning**, not an error: the executor treats it as a no-op and says so rather than failing. |
| `clearStreamStats` | `streamIds` (list[int], `min_length=1`, all `> 0`, no duplicates) | Duplicates are refused at schema level with the custom error `type` `duplicate_stream_ids`. Stream ids that no longer exist are **warnings** only, deliberately, so orphaned probe stats stay clearable. |

**Over MCP** (bead `enhancedchannelmanager-dfq2g`). The MCP service key may apply only the operation types whose direct route it may call. `setProfileMembership`, `restoreChannelGroup` and `clearStreamStats` mirror routes it may not call, so a request from the MCP key that contains any of them gets `403` naming the refused types, before validation or any write, with `validateOnly` true or false. Nothing in that request is applied. Human callers are unaffected. See `docs/auth_middleware.md`.

Request-level fields: `operations` (required list), `groupsToCreate` (opt list of `{name, ...}` dicts to create before processing), `validateOnly` (bool, default `false`: return `validationIssues` without applying), `continueOnError` (bool, default `false`), `consolidate` (bool, default `false`: collapse redundant ops first), `proceedWithoutDispatcharrBackup` (bool, default `false`), `sessionChannelCount` (int `>= 0`, opt).

**Dispatcharr backup first** (bead `enhancedchannelmanager-ppx8o`). A request whose operations touch 50 or more distinct channels (existing `channelId`s and `channelIds`, plus each `createChannel`) first asks Dispatcharr for a backup and waits, up to 240 seconds, for Dispatcharr to report it complete, before the job is enqueued. `validateOnly` requests take no backup. `sessionChannelCount` lets a client that splits one change into several requests (Edit Mode's Apply All) give the whole change's count; it can only raise the request's own count. Requests sharing one `X-ECM-Batch-Id` take one backup between them. If the backup cannot be taken the request answers `409` and nothing is enqueued:

```json
{"detail": {"code": "dispatcharr_backup_failed",
            "message": "The bulk channel edit (60 channels) was not started: ECM could not take a Dispatcharr backup first. ...",
            "reason": "Dispatcharr reported that the backup failed. ...",
            "override": "proceedWithoutDispatcharrBackup"}}
```

Sending `proceedWithoutDispatcharrBackup: true` goes ahead without a backup and journals `backup_skipped` (category `dispatcharr_backup`) with the caller's mutation source. When a backup was taken or already covered the batch, the `202` body carries `dispatcharrBackup: {status: "taken"|"covered", filename, ...}`. The POST is exempt from the 30-second request timeout because of the wait.

Every negative channel reference is a request-local dependency, not an ordinary id. It must target exactly one `createChannel` that appears earlier in the raw operation list. This common rule covers every `channelId` field above and every entry in `bulkAssignChannelNumbers.channelIds`. Dangling and forward references, duplicate create temp ids, and nonnegative create temp ids return `422` before a background job or upstream mutation begins. The effective operation list is checked again after optional consolidation. `continueOnError` does not relax these dependency checks, stream-plan permutation checks, or `expectedStreamIds` intent checks.

`groupIdMap` maps a group **name** to a real id. It is not a list of groups this batch created: Phase 1 also puts groups it resolved by name into the same map.

#### The response is a job handle, not the envelope

`POST /api/channels/bulk-commit` has **two response shapes**, and the default is the one that does not carry the result:

| Request | Status | Body |
|-|-|-|
| `validateOnly: true` | `200` | The full envelope, synchronously. Validation runs against ECM-cached lookups plus a single Dispatcharr page fetch, so it fits the request budget. |
| `validateOnly: false` (**the default**) | `202` | `{ "job_id": str, "status": "running", "message": str }`. The work runs in a supervised background task. |

Poll `GET /api/channels/bulk-commit/{job_id}` until the status is terminal:

- `{ job_id, status: "running" }`
- `{ job_id, status: "failed", error: str }`
- `{ job_id, status: "completed", result: <envelope> }`

**The job is evicted the moment a terminal read succeeds**, so a second poll for the same id returns `404`. Read the result once and keep it. Abandoned jobs are pruned after 30 minutes.

**The poll takes the POST's gate** (`RequireAdminIfEnabled`, bead `enhancedchannelmanager-04c0u.14`): when authentication is enabled, an anonymous caller gets `401` and an authenticated non-admin gets `403`, and a refused read leaves the job in place. The MCP service key is admitted, so the MCP bulk-commit tool keeps polling. With `require_auth` false the gate does not apply, as for the POST. `GET /api/emby/clear-logos/{job_id}`, which has the same single-read shape, takes the same gate as `POST /api/emby/clear-logos`.

This shape exists because an Apply All over a large lineup does not fit inside the 30-second gateway budget. It predates the numbering work and is easy to miss, because everything below describes the **envelope**, which on the default path arrives under `result`, not as the POST body.

#### The envelope

`{ success, operationsApplied, operationsFailed, operationsPartiallyApplied, errors, tempIdMap, groupIdMap, validationIssues, validationPassed, partial, normalizationFailures, journalRowsUnwritten, numberingRecovery }`.

All thirteen keys are initialised unconditionally, so **every one is present** on every path that returns this envelope. Branch on values, never on key presence. One early return is shorter: a profile-recovery request whose Dispatcharr destination changed returns only `success`, `operationsApplied`, `operationsFailed`, `errors`, `tempIdMap`, `groupIdMap` and `settledOperationIndexes`, with nothing applied. Pre-validation (missing referenced channels or streams) surfaces in `validationIssues` on a success status. Only schema-shape failures produce a `422`.

`BulkCommitResponse` in `backend/routers/channels.py` declares all thirteen, plus the three conditional fields (`profileRecoveryBinding`, `settledOperationIndexes`, `settledChannelNumbers`), and `backend/tests/routers/test_bulk_commit_response_contract.py` fails if the handler returns a field the model does not declare. It is still not wired as a `response_model`: the default path returns a 202 job envelope and the result arrives inside the poll response, so FastAPI never validates it.

**`normalizationFailures`** is the batch counterpart of the [`normalization` block on `POST /api/channels`](#post-apichannels-the-normalization-disclosure-block). It is **always present** and is an empty list on a clean batch, so check its length rather than probing for the key. It carries one entry per `createChannel` operation that set `normalize: true` and did not get it:

```json
{
  "normalizationFailures": [
    {
      "tempId": -3,
      "name": "US: CNN",
      "nameApplied": "US: CNN",
      "error": "normalization engine unavailable"
    }
  ]
}
```

Those operations **applied**. They appear nowhere in `errors`, `operationsFailed` does not count them, and `success` stays `true`: the channel exists, it simply carries the raw name. That is the whole reason the list is needed, since the outcome is otherwise indistinguishable from `normalize: false`. The MCP `bulk_commit_channels` tool renders the list (first 10 entries) below any validation issues.

Both fields are additive (bead `enhancedchannelmanager-e9e5o`): a caller that never sends `normalize` on any operation sees an empty list and an otherwise unchanged envelope.

`normalize` on `createChannel` is still accepted, but **ECM's own Edit Mode no longer sends it.** The Create Channels dialog resolves the final name client-side before staging, precisely so no backend pass can normalize an already-normalized name a second time (the staged name carries the channel-number and country prefixes applied on top of the engine's output). In practice `normalizationFailures` therefore reports on third-party REST and MCP callers, not on the ECM UI.

### `errors`: an entry may say the write already landed

The `errors` array is **heterogeneous**. Most entries describe one submitted operation; four kinds describe something outside the operation list and carry only `operationId` and `error`:

| `operationId` | Means |
|-|-|
| `create-group-{name}` | A Phase 1 group creation failed |
| `bulk-commit-journal` | The journal flush failed. See [`journalRowsUnwritten`](#journalrowsunwritten-the-write-landed-the-audit-trail-did-not) |
| `bulk-commit-numbering-recovery` | A half-applied numbering plan could not be fully put back. See [`numberingRecovery`](#numberingrecovery-what-to-do-by-hand) |
| `bulk-commit` | The run crashed outside the per-operation handler |

A per-operation entry carries `operationId` (`op-{index}-{type}`), `operationType`, `error`, and whichever of `channelId`, `channelName`, `streamId`, `streamName` and `entityName` apply. Note `channelId` here is the id **as submitted**, so for a staged create it is the negative temp id, not the resolved one.

One field on that entry changes what a caller must do:

```json
{
  "operationId": "op-4-createChannel",
  "operationType": "createChannel",
  "error": "journal row could not be written",
  "applied": true
}
```

**`applied: true` means the upstream write LANDED and only ECM's own bookkeeping afterwards failed. Do not retry this operation.** Retrying is what creates the entity a second time, which is the whole reason the flag exists.

Such an operation **is counted in `operationsApplied` and is never counted in `operationsFailed`.** That is not a convention. `backend/bulk_commit_accounting.py` makes `OperationLedger` the only writer of both counters, and `bulk_commit_accounting_violations` audits the finished envelope by partitioning `errors` on exactly this flag: an entry without `applied: true` must correspond to something counted in `operationsFailed` or to a setup failure. A mismatch raises `BulkCommitAccountingError` rather than logging, so it cannot ship as a quiet log line.

An `applied: true` entry does still force `success: false`, and sets `partial: true` whenever anything else in the batch applied cleanly.

### `operationsPartiallyApplied`: the operation failed, but writes of its own landed

`operationsPartiallyApplied` (int, always present, `0` normally) counts operations that are **already counted in `operationsFailed`** and that made upstream writes of their own before failing. It is a subset of the failures, never an extra category, so `operationsApplied + operationsFailed` still equals the number of operations submitted. A consumer that adds all three together will overcount.

One operation type reaches this today. `deleteChannelGroup` has two upstream side effects in sequence: it reparents the group's member channels to the fallback group, then deletes the now-empty group. If the reparent lands and the delete fails, the operation has genuinely failed (the group is still there) while the channels really did move, and they stay moved. Before bead `enhancedchannelmanager-1e4at` the envelope had one outcome per operation and could only say "failed", which reads as "nothing happened" and sends an integrator back to retry against a membership that has already changed underneath them.

The count says how many; `errors[].sideEffectsLanded` says which:

```json
{
  "operationsPartiallyApplied": 1,
  "errors": [
    {
      "operationId": "op-2-deleteChannelGroup",
      "operationType": "deleteChannelGroup",
      "error": "409 Conflict",
      "sideEffectsLanded": true
    }
  ]
}
```

Four properties this contract holds, all audited by `bulk_commit_accounting_violations` rather than left to convention. A mismatch raises `BulkCommitAccountingError` instead of logging, so it cannot ship as a quiet log line:

- **Every partially-applied operation names itself.** The number of `errors` entries carrying `sideEffectsLanded: true` must equal `operationsPartiallyApplied`. A count with nothing naming the operation would say work was left behind somewhere without saying where, which is most of the value gone.
- **`sideEffectsLanded` and `applied` are different claims and never co-occur.** `applied: true` means the operation's own outcome landed and only ECM bookkeeping failed afterwards. `sideEffectsLanded: true` means the outcome did **not** land and something else did. The audit partitions `errors` on `applied`, so a `sideEffectsLanded` entry is one of the genuine failures.
- **`operationsPartiallyApplied` can never exceed `operationsFailed`.**
- **`partial` now counts it as landed work.** A run whose only operation failed after landing a write reports `operationsApplied: 0` and still returns `partial: true`, because the caller has something to reconcile. Reading `partial` as "some operation succeeded" was never quite right and is now definitely wrong; read it as "state changed and the run did not finish cleanly".

**What to do with a non-zero count: reconcile before retrying, do not retry blindly.** The operation is safe to retry only once you know what its landed writes did. For `deleteChannelGroup` that means checking where the group's channels are now; the Journal records one row per moved channel under the run's batch id. The MCP `bulk_commit_channels` tool renders these entries in their own **PARTIALLY APPLIED** block, separate from both the applied-incomplete list and the plain failures, for exactly this reason.

### `journalRowsUnwritten`: the write landed, the audit trail did not

`journalRowsUnwritten` (int, always present, `0` normally) counts this run's journal rows that could not be written, including the batch summary row.

**Non-zero means the mutations landed and their record did not, so the operations must not be retried.** It is accompanied by a `bulk-commit-journal` entry in `errors` and forces `success: false`, but it does **not** inflate `operationsFailed`, because nothing upstream failed.

**The same field, with the same meaning, now rides on every single-mutation channel endpoint** (bead `enhancedchannelmanager-ftidn`). `journal.log_entry` reports a failed write by returning `None` and never raises, so an endpoint that called it for its effect and discarded the result could not tell a journalled mutation from an unjournalled one. A read-only, unavailable or full journal database produced a landed Dispatcharr change, no row, and a `200` that mentioned neither.

Eleven endpoints in `backend/routers/channels.py` carry it, plus `DELETE /api/channel-groups/{id}`:

| Endpoint | Where the field lands |
|-|-|
| `POST /api/channels` | On the returned Dispatcharr channel object |
| `PATCH /api/channels/{id}` | On the returned Dispatcharr channel object |
| `DELETE /api/channels/{id}` | On `{success, journalRowsUnwritten}` |
| `POST /api/channels/{id}/add-stream` | On the returned Dispatcharr channel object |
| `POST /api/channels/{id}/add-streams` | On the ECM wrapper alongside `channel`, `added`, `skipped`, `total_streams` |
| `POST /api/channels/{id}/remove-stream` | On the returned Dispatcharr channel object |
| `POST /api/channels/{id}/reorder-streams` | On the returned Dispatcharr channel object |
| `POST /api/channels/assign-numbers` | On the returned assignment result object |
| `POST /api/channels/merge` | On the returned Dispatcharr channel object |
| `POST /api/channels/bulk-merge` | On the ECM wrapper alongside `merged`, `failed`, `results` |
| `POST /api/channels/clear-auto-created` | On the ECM wrapper alongside `status`, `updated_count` and the rest |
| `DELETE /api/channel-groups/{id}` | On the `deleted` outcome only. See [`DELETE /api/channel-groups/{id}`](#delete-apichannel-groupsid) |

Three properties worth knowing before you write a client against it:

- **It rides on the `2xx`, never as a `5xx`.** The mutation landed. Telling a caller otherwise is what makes an integrator retry a change that already applied.
- **The advisory can be dropped when the response is not an object.** Seven of these endpoints return whatever Dispatcharr answered with. When that is not a JSON object there is nowhere to hang the field, so ECM **omits it** and logs the lost rows rather than inventing a wrapper. A caller cannot distinguish that case from an older build by inspecting the body. Dispatcharr answers with an object on every observed path, so this is a defensive branch rather than an expected one.
- **The no-op branches report `0` rather than nothing.** `add-stream`, `add-streams` and `remove-stream` return early when the requested state already holds. No write happened, so no row was owed, and the field is still set to `0` so a caller does not have to know which exit it got.

**The other request handlers that journal a change carry it too** (bead `enhancedchannelmanager-ftidn`, second pass). Same field, same rules, on the object the endpoint already returned; nothing else in the body changes:

| Router | Endpoints |
|-|-|
| M3U | `POST /api/m3u/accounts`, `PUT` and `PATCH /api/m3u/accounts/{id}`, `DELETE /api/m3u/accounts/{id}`, `POST /api/m3u/upload`, `PATCH /api/m3u/accounts/{id}/group-settings`, `POST /api/m3u/accounts/{id}/group-auto-sync-toggle` (changed outcome), `POST`/`PATCH`/`DELETE /api/m3u/server-groups[/{id}]`, `PUT /api/m3u/digest/settings` |
| EPG | `POST /api/epg/sources`, `PATCH` and `DELETE /api/epg/sources/{id}`, `POST` and `DELETE /api/epg/sources/{id}/sd-lineups`, `POST /api/epg/channels/{id}/link` |
| Auto-creation | `POST /api/auto-creation/rules`, `PUT` and `DELETE /api/auto-creation/rules/{id}`, `POST /api/auto-creation/rules/bulk-update`, `POST /api/auto-creation/rules/{id}/duplicate`, `POST /api/auto-creation/run/commit` (on the `202`), `POST /api/auto-creation/reset-circuit-breaker`, `POST /api/auto-creation/executions/{id}/rollback`, `POST /api/auto-creation/executions/{id}/restore-snapshot`, `POST /api/auto-creation/import/yaml` |
| Other | `DELETE /api/channel-groups/orphaned` (when something was deleted), `POST`, `PATCH` and `DELETE /api/cloud-targets[/{id}]`, `POST`, `PUT` and `DELETE /api/sync-targets[/{id}]`, `POST /api/settings`, `POST /api/normalization/apply-to-channels` (execute), `PUT /api/event-sync/team-aliases`, `POST /api/event-sync-exclusions`, `DELETE /api/event-sync-exclusions/{id}`, `POST /api/event-sync-reviews/{id}/accept` and `/reject` |

The partial channel-profile clear on `PATCH /api/m3u/accounts/{id}/group-settings` is a `503` with a string `detail`; when its breadcrumb row is lost the detail says so in a sentence instead.

**Three deletes changed from `204` to `200` to carry it** (bead `enhancedchannelmanager-hjtln.7`, PO decision 2026-11-29): `DELETE /api/cloud-targets/{id}`, `DELETE /api/sync-targets/{id}` and `DELETE /api/event-sync-exclusions/{id}` used to answer `204 No Content`. They now answer `200` with the body `{"journalRowsUnwritten": n}`, and nothing else in it. The field is always present: `0` normally, `1` when the delete's Journal row could not be written. A lost row is still logged at ERROR by identifier. A client that checked for `204` exactly must accept `200`; one that treated any `2xx` as success needs no change. `404` and the other error responses are unchanged.

**Paths with no caller follow the PO split of 2026-08-16** (`backend/journal_residue.py`):

- **A task run's own lifecycle rows** (start, cancel, fail, complete, error) and other rows recording what ECM itself did (a skipped run, a failed upload, an insecure-TLS audit row) are counted on the run's `TaskExecution` row. `GET /api/tasks/{id}/history` entries carry `journal_rows_unwritten` (int, always present, `0` normally). The task is not failed and no alert is raised for them.
- **A row recording a change the run made** (a smart-sort reorder after a probe, a pruned backup, a landed cloud upload, an applied cross-instance sync) also counts there, and **amends the run's one completion alert**: a success becomes "Completed with Warnings" and the message gains a sentence saying how many rows were lost. A task that suppressed its own completion alert gets one warning for this. Outside any task run the path amends its **own** completion alert when it has one: the M3U and EPG refresh pollers, and a probe started from the UI, whose single "Stream Probe" notification and alert carry one sentence counting every reorder row it lost. Only a batch with no completion alert of its own (or a probe cancelled after reordering, whose notification is deleted) raises a separate warning, and then **exactly one for the whole batch**, never one per row.
- **A success that loses mutation rows is reported as a warning, which changes who hears about it.** A task with `alert_on_success` on and `alert_on_warning` off (the **Success** and **Warning** boxes under **Alert Types** in the task editor) normally gets an external alert for a clean run; when a run's mutation rows are lost, that alert is sent as a warning instead and is therefore not delivered externally. The in-app notification and the `TaskExecution` row still carry it. This is deliberate and unchanged; tick **Warning** if you need it delivered.
- Viewer watch start/stop rows in `bandwidth_tracker.py` are observational and have no run to carry a count; a lost one is logged by `journal.py` at ERROR, and nothing else.

**Do not read `journalRowsUnwritten: 0` as a statement about the journal's reliability generally.** It describes the one request it rode on.

### `numberingRecovery`: what to do by hand

`numberingRecovery` (list, always present, empty normally) is populated only when a numbering plan was half-applied **and** at least one channel could not be put back, either because its compensating write also failed or because ECM never read the number it held before the batch. Each entry names one channel and the exact step that fixes it:

```json
{
  "numberingRecovery": [
    {
      "channelId": 812,
      "channelName": "BBC One",
      "currentNumber": 204.0,
      "targetNumber": 101.0,
      "step": "Set \"BBC One\" (channel 812) back to channel number 101; this run left it on 204.",
      "error": "502 Bad Gateway"
    }
  ]
}
```

`currentNumber` and `targetNumber` are `float | null`. `currentNumber` is left out when the channel sits on a number Dispatcharr chose and ECM did not read back (a range with no `startingNumber`); the `step` then says so instead of naming a number. `targetNumber` is left out (never `null`, which would mean "no number") when ECM never read the channel's number before the batch changed it, for example a lineup row with no `channel_number`, or a channel this batch created whose create response carried none. ECM sends **no** compensating write for such a channel, because writing `null` would clear a number it may have had; the `step` says ECM does not know what to restore and names where the run left it. The `bulk-commit-numbering-recovery` entry in `errors` carries no per-channel detail of its own; it points here and says not to retry the batch until these are fixed.

**Be clear about the guarantee.** ECM guarantees a compensating write is *attempted* for every numbering write that landed on a channel whose previous number it read, newest-first, then dependency-ordered, except where that previous number is now held by a channel that stays where it is (one whose number ECM never read, or one left in place for this same reason). Such a write would put two channels on one number, so it is not sent; both channels appear in `numberingRecovery`, each step naming the other. The same applies to a channel whose own compensating write fails: it stays where it is, and any later compensating write that would move another channel onto its number is not sent (bead `enhancedchannelmanager-hjtln.1`). Compensating writes go in dependency order, so the write that vacates a number is always attempted before any write that targets it. The exception is a swap or longer cycle, which shares one number for a moment, as the forward plan does; if the write that ends the overlap fails, that channel's `numberingRecovery` step is what separates the two. It does **not** guarantee the compensating write succeeds, and it cannot: Dispatcharr 0.28.x offers no conditional update, so this is a best-effort repair rather than a rollback. Where the repair fails, `numberingRecovery` is the operator's instruction list. Two further limits worth knowing: compensation runs only when the plan is genuinely half-applied, and it does not run at all on the crash or cancellation paths, which sit outside the block that performs it.

### Validation issues

`validationIssues` entries always carry `type`, `severity` and `message`. Seven `type` values exist:

| `type` | Severity | Extra fields |
|-|-|-|
| `missing_channel` | error | `operationIndex`, `channelId`, sometimes `channelName` / `streamId` |
| `missing_stream` | error, or **warning** from `clearStreamStats` | `operationIndex`, `streamId`, and on the error form `channelId` / `channelName` |
| `invalid_operation` | error (unknown profile), or **warning** (`restoreChannelGroup` on a group that is not hidden) | `operationIndex`, and `channelId` on the error form |
| `numbering_preflight_unavailable` | error | none |
| `duplicate_channel_number` | error | `channelNumber`, `channelIds`, `operationIndex`, `operationIndexes`, `channelId` |
| `invalid_channel_number` | error | same set as above |
| `group_delete_would_hide` | error | `operationIndex`, `groupId` |

On `duplicate_channel_number` and `invalid_channel_number`, `operationIndex` is simply the first element of `operationIndexes`, and `channelId` the first of `channelIds`. They are scalars kept for schema compatibility, not independent facts.

**Which numbers count as the same number.** Duplicate detection and write ordering compare numbers on ECM's tenths grid: each number goes to the nearest tenth, so `7` and `7.0` are one number and `7.1` another. A number set outside ECM with more than one decimal collapses onto its nearest tenth, and an exact half (`8.25`, `8.35`, `-0.15`) goes to the **even** tenth (`8.2`, `8.4`, `-0.2`). The browser uses the same rule, so Edit Mode and the server agree on every lineup (bead `enhancedchannelmanager-0l16v`; both sides are tested against `frontend/src/utils/channelNumberVectors.json`). Baselines are compared differently, exactly when off the grid; see [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel).

**`numbering_preflight_unavailable` is the one to handle deliberately.** It is raised when the batch places a channel but ECM could not read the current lineup to check the resulting final state against. Under the **default `continueOnError: false` it refuses the commit**: nothing is executed, and because execution never started there is no journal trace at all. Under `continueOnError: true` the run proceeds unchecked, which is what ECM's own Edit Mode sends, because by that point the browser has already run its own preflight against a lineup it fetched itself.

A batch that places nobody is never refused on this ground. "Places a channel" means a create carrying an explicit number, an `updateChannel` whose `data` contains `channel_number`, or a `bulkAssignChannelNumbers` with a non-empty `channelIds`.

**`group_delete_would_hide` always refuses the request**, whatever `continueOnError` says. It is raised once per group named by a `deleteChannel`'s `withGroupId` (on a `channelId` of 0 or more; a temp channel's delete is not checked) when an M3U account is associated with that group, or when ECM could not read the association. Nothing is executed. ECM's Edit Mode sends the same operations with `validateOnly: true` before an Apply All writes anything (bead `enhancedchannelmanager-hjtln.14`).

### `acknowledgedDuplicate`: consent to a specific collision

Accepted on `updateChannel` and `createChannel` only. Both fields are **required**, with no defaults:

```json
{ "acknowledgedDuplicate": { "number": 102, "occupantChannelIds": [57] } }
```

It is ECM bookkeeping and is never forwarded to Dispatcharr. It tells the final-state preflight that this collision is deliberate, so it is not reported as a duplicate.

Three properties that are easy to get wrong:

- **The occupants are load-bearing, not decoration.** Consent is checked as a subset test against who actually stands on the number. Consenting to share `102` with `{57}` while `{57, 91}` really stand there is **refused**, because the operator was never shown 91. The reverse (consenting to `{57, 91}` while only `{57}` stands) is accepted. The same subset test (not equality) governs the third place an acknowledgement is judged, `planLedgerRestore` in `frontend/src/utils/stagedLedgerStorage.ts`, which decides whether a confirmation survives a dead session. All three agree deliberately: a restore stricter than the Apply it precedes re-interrogates the operator about a collision Apply then accepts unasked.
- **A caller meaning "nobody was there" must send `[]` explicitly.** There is no default, precisely so that omission cannot be read as consent.
- **It replaces, it does not accumulate.** A later placement of the same channel that carries no acknowledgement clears the earlier one.

### Numbering baselines: required on every numbering write to an existing channel

**Breaking change in 0.18.2-0088.** `PATCH /api/channels/{id}` joined it in a later build; the CHANGELOG names which. Every write that changes an existing channel's number must carry the number its caller last read for that channel, its *baseline*. ECM refuses a write whose channel has moved since, and refuses a write that carries no baseline rather than assuming one. This holds on every numbering path:

| Path | Field | Required when |
|-|-|-|
| `bulk-commit` `updateChannel` | `expectedNumber: {"number": n}` | `data` contains `channel_number` and `channelId` is not negative |
| `bulk-commit` `bulkAssignChannelNumbers` | `expectedNumbers: {"<channel id>": n, ...}` | for every non-negative id in `channelIds` |
| `POST /api/channels/assign-numbers` | `expected_numbers: {"<channel id>": n, ...}` | for every id in `channel_ids` |
| `PATCH /api/channels/{id}` | `expectedNumber: {"number": n}`, in the body beside the channel fields | the body contains `channel_number` |

`n` is any finite number, or `null` for "I read this channel and it had no number". A baseline describes a number you **read**, not one being written, so it is not held to the channel-number write contract: a number set outside ECM, such as `8.25` or `-1`, is a valid baseline. When both the baseline and the server's number are on ECM's one-decimal grid, the comparison is on that grid, the same canonical slot used for duplicate detection: `7` matches `7.0`, and float dust such as `0.7 + 0.1` matches `0.8`, while `8.2` and `8.3` differ. When either is off the grid (more than one decimal, so set outside ECM), the comparison is **exact**: a baseline of `8.25` matches only `8.25`, and a channel moved from `8.25` to `8.2` or `8.3` is a `409`. Echo the number exactly as you read it. `NaN`, infinity, a JSON `true`/`false`, and an integer too large to be a float (such as a 400-digit literal) are `422` with error `type` `channel_number_baseline`. The number being written (`data.channel_number`, `startingNumber`, `starting_number`) keeps the write contract exactly as before, so `8.25` there is still `422`. A negative id is a channel created earlier in the same request, which nobody else can have moved, so it takes no baseline and may not carry one. A map entry for a channel the write does not number is also refused, because it would read as protection it does not give. Send the number from your own read of the channel (`GET /api/channels`, `GET /api/channels/{id}`); fetching it immediately before the write only to fill this field defeats the check.

A body that contains `channel_number` counts as a numbering write whatever value it carries, so clearing the number (`null`) or resending the number the channel already has also needs a baseline. This is the rule `updateChannel` has always applied.

Callers written before this change get `422` until they send baselines. ECM's own UI (including undo and redo outside Edit Mode, the Guide's channel editor and the inline number editor), the MCP `update_channel` and `assign_channel_numbers` tools, and the MCP `bulk_commit_channels` tool's documented operation shapes all send them.

**Refusal shapes.**

- **A missing or misplaced baseline is `422`** before any job starts or anything is written. The error `type` is `missing_channel_number_baseline` and its `msg` names every offending operation index and channel id in one message, for example `Operation 0 (bulkAssignChannelNumbers): expectedNumbers has no baseline for channel(s) 1, 3. Send, for each channel, the number your change was based on (null for no number)`.
- **A stale baseline on `bulk-commit`** fails only that operation, exactly as a stale `expectedNumber` always has: an ordinary entry in `errors`, counted in `operationsFailed`, with no `applied` flag because nothing landed, and the rest of the batch's numbering put back by the compensation pass. The entry carries `concurrentNumberChanges`, one `{channelId, baselineNumber, serverNumber}` per moved channel, the same shape Edit Mode's keep-mine / take-theirs reconcile binds a decision to. A range is refused **whole**, with no upstream call: its numbers are positional, so there is no partial range to write.
- **A stale baseline on `POST /api/channels/assign-numbers`** is `409 Conflict` with `detail: {"message": "...", "concurrentNumberChanges": [...]}`, before the upstream assign call. Nothing is written.
- **A stale baseline on `PATCH /api/channels/{id}`** is the same `409 Conflict` shape, with one entry in `concurrentNumberChanges`, before the upstream PATCH. Nothing in the body is written, including fields other than the number, and no Journal row is written.

The bulk-commit envelope's `createdChannelNumbers` maps each created channel's real id to the number Dispatcharr reported creating it on. A later request that numbers such a channel sends that value as its baseline; Edit Mode does this when one Apply creates channels and then numbers them. The same holds for any plan split across several requests: each request is checked against the lineup as it stands when that request arrives, so a channel an earlier request settled must carry the number it settled on (`settledChannelNumbers`, when `returnSettledOperationIndexes` is set), while a channel no earlier request touched keeps the number you originally read. Edit Mode, which sends a large Apply in requests of 200 operations, does exactly this.

**The check-to-write race is a documented limitation, not compare-and-swap.** Dispatcharr 0.28.x has no conditional write: its schema contains no `If-Match`, `If-None-Match`, `If-Unmodified-Since`, `ETag` or `412`, and neither `Channel` nor `PatchedChannel` carries a version or modified-at field. ECM compares the baseline against its own read (the lineup at the start of a bulk-commit run, the per-channel reads `assign-numbers` makes just before writing, or the read of the channel `PATCH` makes just before its own), then writes. A change that lands between that read and the write is still overwritten, and nothing can detect it. What the check closes is the much wider window between the caller's read and ECM's.

**ECM's own same-run automation is exempt; rollback reads and reports.** The Channel Pipeline writes channel numbers to Dispatcharr directly, without going through these routes. Its Set Channel Number action and its automatic renumber passes (the rule `sort_field` renumber, the `sort_group` renumber and the renumber after orphan cleanup) plan and write their numbers within one run, so they carry no baseline and read nothing before writing (PO decision 2026-11-29, bead `enhancedchannelmanager-hjtln.6`). Only the legacy rollback of a run with no pre-run snapshot restores saved channel numbers, whether or not the run merged streams (bead `enhancedchannelmanager-hjtln.8`). It reads each channel and compares the number with the one the run finally left, but since PO decision 2026-12-05 (beads `enhancedchannelmanager-96wbv` and `enhancedchannelmanager-rmjpm`) a mismatch no longer stops the restore: a rollback rolls back. The read-only rollback preview warns beforehand which later numbers it would replace and which restored numbers another channel uses, and the result lists both again (see `POST /api/channel-pipeline/executions/{id}/rollback`). From bead `enhancedchannelmanager-wbqlf` until then, a number somebody had changed was left as found. The snapshot restore, which most direct runs use, never writes channel numbers. [Architecture](architecture.md#channel-number-writes-and-the-numbering-baseline-rule-hjtln6--wbqlf) lists each write site.

### `expectedNumber`: refuse to overwrite a change you have not seen

On `updateChannel`. It is a **wrapper object, not a bare number**:

```json
{ "expectedNumber": { "number": 101 } }
```

The wrapper exists because `null` is a legitimate expectation, meaning "I believe this channel has no number", and a bare optional cannot tell that apart from "I am making no claim". **The object's presence is the claim; its `number` is the value.** Document and send it as `{number: number | null}`, never as `expectedNumber: 101`.

Semantics:

- Ignored entirely unless `data` carries `channel_number`. An operation that does not write the number cannot overwrite anyone's change to it. When `data` does carry `channel_number` on an existing channel, it is required.
- Compared against the lineup snapshot taken **at the start of the run**, not the running working copy, so an earlier operation in the same request moving the channel is not reported as a conflict.
- On mismatch the PATCH is **not sent**. The operation becomes an ordinary per-operation error entry and increments `operationsFailed`; it is not an HTTP `409` and carries no `applied` flag, because nothing landed.
- If the lineup could not be read at all, the operation is refused rather than attempted.

**It is a check, not a guarantee**, and that was measured rather than assumed: the live Dispatcharr 0.28.x schema contains no `If-Match`, `If-None-Match`, `If-Unmodified-Since`, `ETag` or `412`, and neither `Channel` nor `PatchedChannel` carries a version or modified-at field. A change landing between ECM's read and its PATCH is still lost. What it closes is the much wider window between a browser reading the lineup and the executor writing to it.

Range assignments carry the per-channel form, `expectedNumbers`, described in [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel). Consolidation splits it with the range, so each regrouped range carries exactly its own channels' baselines.

### Range assignment defaults

`bulkAssignChannelNumbers` has three edge cases worth stating exactly:

- **`startingNumber` omitted lets Dispatcharr choose, whatever `consolidate` says.** The executor sends no starting number, so Dispatcharr chooses the numbers and returns none of them. Under `consolidate: true` a request containing such an operation is **not consolidated at all**: it runs exactly as submitted, as it would under `consolidate: false`, because Dispatcharr picks from the lineup as it stands when the call lands, and folding or reordering any other write across that call could change what it picks. (Consolidation used to materialise the omitted start as `1`, so the two settings asked Dispatcharr for different outcomes.) ECM's own UI always sends an explicit start and is unaffected. After the assign, ECM reads each channel back, one GET per channel, as `POST /api/channels/assign-numbers` does, and journals the number it observed. A channel whose read fails keeps a row reading "Changed channel number from X; Dispatcharr chose the new number and ECM has not read it back", with no `channel_number` in `after_value`; the commit's result is unaffected. Later operations in the same batch, numbering compensation and `numberingRecovery` treat such a channel's number as unknown rather than assuming one, and `settledChannelNumbers` reports it only with the number read back, leaving it out when the read failed. **The final-state preflight does not check those numbers**, because there is nothing to check before Dispatcharr chooses: the request gets one `validationIssues` entry per such operation with `type: "unverifiable_channel_number"`, `severity: "warning"`, `channelNumber: null` and the affected `channelIds`. A warning does not set `validationPassed` to `false` or stop the commit. A later operation in the same request that gives one of those channels an explicit number is checked as usual. Send `startingNumber` explicitly unless you need Dispatcharr to choose.
- **An explicit `0` is honoured.** Zero is in contract, and an earlier implementation that collapsed "omitted" and "explicitly zero" into one branch was fixed deliberately.
- **An empty `channelIds` is a no-op only under `consolidate: true`.** With `consolidate: false` the executor still issues one upstream assign call with an empty id list and records the operation as applied. It changes no channel, but calling it a pure no-op overstates it.

### What `consolidate` guarantees

`consolidate` defaults to `false` and none of this runs unless it is set. ECM's own Edit Mode always sets it.

Consolidation collapses redundant operations, and the property it exists to hold is:

**Submitted last-write-wins on `channel_number` is preserved across operation kinds, and exactly one emitted operation writes any given channel's number.**

The exception is a request containing a `bulkAssignChannelNumbers` with no `startingNumber`: it is passed through unconsolidated, in submitted order, so its outcome is the `consolidate: false` outcome. See [Range assignment defaults](#range-assignment-defaults).

Stream add, remove, and reorder operations are deliberately not folded, deduplicated, or hoisted. Their submitted relative order is their meaning without an authoritative starting snapshot: `add 55`, `add 56`, `reorder [56, 55]` must execute in that order. Pre-validation simulates those operations from the fetched existing-channel snapshot, or from an empty list at a temp channel's create position, and validates each reorder where it occurs. `expectedStreamIds`, when present, is then checked as a required subset of that simulated final state.

Both halves matter. Ownership of a channel's number is decided by **submitted position** across every kind that places a channel (`createChannel`, `updateChannel`, `bulkAssignChannelNumbers`), not per-kind. When a later operation owns the number:

- a superseded `createChannel` is **still emitted, without its number and without its `acknowledgedDuplicate`**, because every operation naming its temp id depends on it existing;
- a superseded `updateChannel` loses `channel_number`, `acknowledgedDuplicate` and `expectedNumber`, and is dropped entirely if nothing else remains to PATCH;
- a range assignment is filtered down to the channels it still owns, and keeps `expectedNumbers` entries for those channels only.

The one-writer property is enforced as a property rather than observed as an outcome: the unit suite asserts it over generated mixed-kind operation lists, with an anti-vacuity control confirming the same check **fails** on the unconsolidated list.

One consequence that surprises people: a `createChannel` records itself as its own number's owner **even when it carries no number**. So a range assignment sent *before* the create it names places nothing.

### The `data` field bag is unvalidated

`updateChannel`'s `data`, and the body of `PATCH /api/channels/{id}`, are **free-form dicts forwarded to Dispatcharr wholesale.** There is no allowlist and no schema. Whatever keys you send are what Dispatcharr receives.

Three key-level checks exist, and they are the only ones:

- `is_radio` (Dispatcharr 0.32 or later, bead `enhancedchannelmanager-svpj0`), on both paths, is the channel's **effective** radio flag. ECM checks the Dispatcharr version first and refuses with `409` and the reason on an older one. On a manual channel ECM writes it to the channel's own `is_radio`. On a channel Dispatcharr auto-created, whose own `is_radio` an M3U refresh resets, ECM writes it to `override.is_radio` instead, so it lasts; `null` there clears the override field and the channel follows its stream again. A non-boolean value is `422`. `effective_is_radio` is Dispatcharr's read-only resolved value: a body that carries it, at the top level or inside `override`, is refused with `422` naming the field, before any upstream call. A body without `is_radio` never reads the version and never touches the flag.
- `channel_number`, on both paths, is held to ECM's canonical channel-number contract. Setting it also requires a baseline: `expectedNumber` beside `data` on the bulk path, and an `expectedNumber` key in the body on `PATCH`, which ECM removes before forwarding. See [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel).
- `channel_group_id`, on the **bulk path only**, is rejected if it is still a negative staging placeholder.

This is a documented residual rather than an unexamined default, tracked as open bead `enhancedchannelmanager-t683u`. The reasoning for leaving it open is recorded there: an allowlist guessed too narrow would silently refuse an Apply All that used to work. The mitigating change already made is that the journal's change describer is now total over the payload, so the surface is auditable even though it is unconstrained.

### `POST /api/channels/bulk-merge`: `sources_failed` and the incomplete-merge action type

A bulk merge moves each group's combined streams onto the target channel and then deletes that group's source channels. **Those are separate Dispatcharr calls, and the deletions can fail while the stream move succeeds.** A per-group result therefore reports both halves (bead `enhancedchannelmanager-ftidn`):

```json
{
  "target_channel_id": 812,
  "target_name": "BBC One",
  "sources_deleted": 1,
  "sources_failed": 2,
  "total_streams": 6,
  "success": true
}
```

`sources_failed` (int, always present) is the number of source channels named for this group that are **still in Dispatcharr** when the group finishes: it counts the deletions that errored and the ones the request never reached, because both leave the channel there. It is always present, so a caller checks a number rather than probing for a key. `success: true` on the group means the group was processed, not that it completed: read `sources_failed` for that.

**The Journal row for the group carries the same fact under its own action type.** A group whose streams moved and whose source channels are all gone writes a `bulk_merge` row. Anything else writes **`bulk_merge_incomplete`**, and its `after_value.undeleted_ids` names the channels that are still upstream. The row's action and prose are finalised from the outcome as each fact lands rather than asserted when the group starts, so a run cancelled mid-flight still leaves a row that describes what actually happened. Filter the Journal on the action type to find the merges that need attention instead of reading every row's description. The envelope and the Journal are built from the same counts, so they cannot tell a caller and an operator different things about one group.

### `POST /api/channels/assign-numbers`: request body

| Field | Type | Notes |
|-|-|-|
| `channel_ids` | list[int] | Numbered in this order. |
| `starting_number` | float, opt | Omitted means Dispatcharr chooses; see below. |
| `expected_numbers` | map of channel id to any finite number or `null`, **required** | The number you last read for every id in `channel_ids`, and no other ids. A missing map or entry is `422`; a channel that has moved since is `409` with `concurrentNumberChanges` and nothing written. See [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel). |

### `PATCH /api/channels/{id}`: `expectedNumber`

The body is the channel field bag described in [The `data` field bag is unvalidated](#the-data-field-bag-is-unvalidated), plus one ECM key:

```json
{ "channel_number": 120, "name": "ESPN 120", "expectedNumber": { "number": 101 } }
```

`expectedNumber` has the shape the bulk-commit `updateChannel` operation uses for the same write: a wrapper whose presence is the claim and whose `number` is any finite number, or `null` for "I read this channel and it had no number". A bare number (`"expectedNumber": 101`) is `422`. ECM removes the key before forwarding the body, so Dispatcharr and the Journal row never see it.

- **Required when the body contains `channel_number`.** Missing is `422` with error `type` `missing_channel_number_baseline` at `loc` `["body", "expectedNumber"]`, before ECM reads or writes anything. A non-finite or boolean `number` is `422` with `type` `channel_number_baseline`.
- **Ignored when it does not.** A body that leaves the number alone cannot overwrite anyone's change to it, so a baseline sent with it is dropped without being checked, as on `updateChannel`.
- **Checked before the write.** ECM already reads the channel before patching it, for the Journal. The baseline is compared against that read. A mismatch is the `409` described in [Numbering baselines](#numbering-baselines-required-on-every-numbering-write-to-an-existing-channel). If the channel cannot be read, nothing is written.
- **The write contract is separate.** `channel_number` itself is still held to the canonical channel-number contract, and an out-of-contract number is `400` whether or not a baseline is present.

### `POST /api/channels/assign-numbers`: omitting `starting_number` costs N extra reads

`starting_number` is optional, and omitting it is a distinct request rather than an edge case: it asks **Dispatcharr** to choose the numbers. Dispatcharr's assign endpoint declares no response body beyond a confirmation string, so the numbers it chose are not in the response and cannot be inferred from the request either. ECM therefore issues one read-back `GET` per channel on that path and finalises each Journal row from what it observes.

Two consequences for a caller:

- **The path where you supply `starting_number` pays none of that cost.** ECM already knows those numbers, so it does not spend N extra round-trips on a several-hundred-channel renumber. Supply the starting number when you can.
- **A read-back that fails does not invent a number.** The assignment landed; only the read failed. That channel's Journal row says the number has not been read back rather than naming one nobody observed, and the failure is logged at WARN. The row is still written.

## Channel Groups

| Endpoint | Description |
|-|-|
| `GET /api/channel-groups` | List all groups |
| `POST /api/channel-groups` | Create group |
| `PATCH /api/channel-groups/{id}` | Update group. The MCP service key may send only `name`; any other field gets `403` naming it (bead `enhancedchannelmanager-spdn1`) |
| `DELETE /api/channel-groups/{id}` | Delete group |
| `GET /api/channel-groups/capabilities` | Which group features the connected Dispatcharr has: `{"custom_groups": {...}, "group_order": {...}}`, each `{supported, reason, dispatcharr_version, min_dispatcharr_version}`. `custom_groups` needs Dispatcharr 0.33 and `group_order` 0.35; `supported` is false with a `reason` on an older or unreadable version. Read-only (beads `enhancedchannelmanager-7bn6e`, `enhancedchannelmanager-cajrr`) |
| `POST /api/channel-groups/order` | Save the channel group order: Dispatcharr 0.35+ `sort_order`, the category order IPTV apps (Xtream Codes `get_live_categories`) show. Body `{"group_ids": [...]}`: the groups to place, in order; they take the slots they hold in the complete current order (rank, then lowest channel number, then id), and every other group, hidden and empty ones included, keeps its slot. ECM always sends Dispatcharr the complete list. Any other body field is refused by name (`422`); an empty list (use reset), a repeated id or an unknown id is refused (`422`) and nothing is sent. `409` with the reason, and nothing sent, before 0.35. Returns `{"status": "saved", "group_ids": [complete order]}` plus `journalRowsUnwritten`; journaled as `group_reorder` with the order before and after. Admin-only; MCP tool `reorder_channel_groups` (destructive: preview, then confirm). Bead `enhancedchannelmanager-cajrr` |
| `POST /api/channel-groups/order/reset` | Clear the saved order of every group (sends Dispatcharr the empty list; groups then follow their lowest channel number). Accepts no body field. Same version, admin and journal rules (`group_order_reset`); MCP tool `reset_channel_group_order` (destructive). Bead `enhancedchannelmanager-cajrr` |
| `POST /api/channel-groups/{id}/claim-custom` | Mark a group custom so an M3U refresh never removes it, even when empty (Dispatcharr 0.33+ `claim-custom`). No body field is accepted: any is refused by name with `422`, for every caller. `409` with the reason, and nothing sent, on a Dispatcharr before 0.33 or one whose version ECM cannot read. Returns the group (`is_custom: true`) plus `journalRowsUnwritten`; journaled as `group_claim_custom`. Admin-only; on the MCP allow-list (`claim_custom_channel_group`). Bead `enhancedchannelmanager-7bn6e` |
| `POST /api/channel-groups/{id}/release-custom` | Remove the custom mark (Dispatcharr `unclaim-custom`). Only an empty group can be released: Dispatcharr refuses otherwise with a generic error naming no channel, so ECM lists the group's channels itself and answers `409` with `{"message", "channels": [{id, name, channel_number}], "channel_count"}`, naming at most 10 with the total (`channel_count` is `null` when ECM cannot find the channels Dispatcharr counted). Same body, version and journal rules as claim (`group_release_custom`); MCP tool `release_custom_channel_group` |
| `GET /api/channel-groups/orphaned` | List orphaned groups (no streams, channels, or M3U association) |
| `DELETE /api/channel-groups/orphaned` | Delete orphaned groups (optionally specify group IDs) |
| `GET /api/channel-groups/hidden` | List hidden channel groups |
| `POST /api/channel-groups/{id}/restore` | Restore a hidden channel group |
| `GET /api/channel-groups/auto-created` | List groups with auto-created channels |
| `GET /api/channel-groups/with-streams` | List groups that have channels with streams |
| `GET /api/channel-groups/stream-warning-exclusions` | The channel groups the Channels pane's "channels without streams" warning skips: `{"groups": [{"id", "name"}], "dropped": [{"id", "name", "reason"}]}`. Every read checks the stored `{id, name}` pairs against Dispatcharr's groups: an entry applies only while its id still has its name; otherwise it moves to the one group with that name (a restore onto another Dispatcharr), or is dropped into `dropped` with the reason, never applied to whatever group now holds the id. `dropped` stays until dismissed. `503` when Dispatcharr's groups cannot be read (no unchecked list is returned). Bead `enhancedchannelmanager-r8wd3` |
| `PUT /api/channel-groups/stream-warning-exclusions` | Change that list: `{"group_ids": [...]}` replaces it, `{"add": [...], "remove": [...]}` edits it, `{"dismiss_dropped": true}` clears the drop notices (combinable with either). Every id must be a Dispatcharr group (else `400`, nothing changed); its current name is stored. At most 500 groups. Admin-only when authentication is on; journaled. Both routes are on the MCP allow-list and no field is refused to the MCP key (`get_stream_warning_exclusions`, `update_stream_warning_exclusions`). A rename through `PATCH /api/channel-groups/{id}` keeps an excluded group excluded; a rename made directly in Dispatcharr cannot be told from a reused id, so the entry is dropped with a notice |

### `DELETE /api/channel-groups/{id}`

Two outcomes, distinguished by `status`, and only one of them deletes anything.

**A group with any M3U account association is hidden, not deleted.** The association does not need auto-sync on: an enabled or disabled association with `auto_channel_sync` off hides the group too, because Dispatcharr itself refuses to delete a group with M3U account associations. The answer names the association that blocked the delete (bead `enhancedchannelmanager-3ot61`; before it, the message said "M3U sync active" whatever the sync flag was):

```json
{
  "status": "hidden",
  "message": "Group hidden, not deleted: it is associated with M3U account 'HD Homerun'. Dispatcharr does not delete a group that an M3U account is associated with. It can be deleted once no M3U account is associated with it.",
  "m3u_account_id": 11,
  "m3u_account_name": "HD Homerun",
  "auto_channel_sync": false
}
```

When several accounts are associated with the group, the fields name one of them, chosen as `get_all_m3u_group_settings` collapses the rows: an account with auto-sync on first, then one whose association has a non-empty `channel_profile_ids` selection, then the lowest account id. With auto-sync on, the message says `(auto-sync on)` after the account name.

**A group with no M3U account association is deleted.** Dispatcharr refuses to delete a group that still holds channels and refuses a null `channel_group_id`, so ECM first moves the members to the fallback group, `Default Group` (`UNGROUPED_TARGET_GROUP_NAME` in `backend/channel_group_reparent.py`), and then deletes the empty group:

```json
{ "status": "deleted", "channels_moved": 3, "journalRowsUnwritten": 0 }
```

| Field | Type | Meaning |
|-|-|-|
| `status` | str | `deleted` or `hidden` |
| `message` | str | Why the group was hidden, naming the associated account. `hidden` outcome only |
| `m3u_account_id` | int or null | The associated M3U account. `hidden` outcome only |
| `m3u_account_name` | str | That account's name, empty when unknown. `hidden` outcome only |
| `auto_channel_sync` | bool | Whether that association has auto-sync on. `hidden` outcome only |
| `channels_moved` | int | Members reparented to the fallback group before the delete. `deleted` outcome only |
| `channels_deleted` | int | Members deleted because `delete_channels=true` was sent. Always `0` on the `hidden` outcome |
| `journalRowsUnwritten` | int | Journal rows this request could not write. Always present on the `deleted` outcome, `0` normally. See [`journalRowsUnwritten`](#journalrowsunwritten-the-write-landed-the-audit-trail-did-not) |

**The `hidden` outcome carries neither `channels_moved` nor `journalRowsUnwritten`, and writes no journal row.** It performs no Dispatcharr write, and it moves or deletes no channels; it records an ECM-side `HiddenChannelGroup` row. Branch on `status` before reading either field.

**`?delete_channels=true` deletes the members instead of moving them, and only when the group itself is deleted (bead `enhancedchannelmanager-hjtln.11`).** The association check runs first. When it hides the group, no channel is touched, `channels_deleted` is `0`, and `message` adds "Its channels were not deleted: ECM deletes a group's channels only when it deletes the group itself." Otherwise each member is deleted (one `delete` journal row each, under the request's batch id), and only on positive evidence from a re-read that it is still in the group; a member that cannot be re-read is moved to the fallback group instead. A channel delete that fails stops the request before the group delete (a `404` means another client already deleted it, so it counts as gone, is not counted in `channels_deleted`, and does not stop the request), and the error names how many channels were already deleted. The route is admin-only with or without this parameter (bead vrjwg), matching `DELETE /api/channels/{id}`. The MCP `delete_channel_group(delete_channels=True)` tool calls this route instead of deleting the channels itself, which is what used to lose the channels of an associated group.

**This route now leaves a journal trail (bead `enhancedchannelmanager-jd3kn`).** It previously wrote nothing at all, neither for the channels it reparents nor for the deletion itself, while the Edit Mode bulk commit wrote both. The same operator-visible action left a full trail through one route and silence through the other, and the silent one is the route the MCP `delete_channel_group` tool and any direct API client take. A successful delete now writes one `update` row per moved channel plus one `group_delete` row, all under one batch id, and each move is recorded as it lands rather than summarised after the delete succeeds.

**When the delete fails after the reparent landed, the error says so.** The channels really did move and they stay moved. An upstream `4xx` keeps its status and its own detail text; anything else answers `500`. Either way, when at least one channel had already been reparented the detail names the count and points at the Journal:

> 409 Conflict — the group still exists, but 3 of its channel(s) had already been moved to 'Default Group' before the delete failed and they stay moved. Check the Journal for which ones before retrying. <!-- em-dash-ok: verbatim quote of the detail string the handler returns -->

Two limits on that advisory, both real:

- **A `500` never carries it to the caller.** `main.sanitized_http_exception_handler` replaces the detail of every `500` to keep internals off the wire, so on a genuine server fault the container log is the only place the advisory reaches a human. It is logged at `ERROR` for exactly that reason.
- **The MCP `delete_channel_group` tool does not relay it.** The tool reports hidden-versus-deleted, the `channels_deleted` count when it asked for deletions, and performs a read-back, but it does not surface `channels_moved` or `journalRowsUnwritten`. An agent that needs them must read the REST response.

**`DELETE /api/channel-groups/orphaned` is not covered by any of this.** It still writes a single summary `cleanup` row and discards the result, so a failed write there is silent. It is one of the sixty-five call sites bead `enhancedchannelmanager-ftidn` deliberately leaves open.

## Channel Health Visibility (auto-hide broken channels)

Bead `enhancedchannelmanager-vw2e3` (GH #1269). Off by default. After a complete probe run (the whole scope of a Stream Probe, not `stream_ids_filter`, not cancelled) ECM hides each channel in the run's groups whose streams were all probed in that run and all broken (probe `failed` or `timeout`, or `success` with a chosen flag), by PATCHing Dispatcharr's `hidden_from_output: true` (0.25+, every client). It shows a channel it hid once one stream's latest probe is `success` without a chosen flag. Other results (`error`, `pending`, a stream not probed in the run, no streams) change nothing. A write-ahead row in `auto_hidden_channels` precedes every hide; ECM only ever shows channels with a row, so a channel hidden by hand is never shown. A channel ECM hid that was shown again while broken becomes an override (`operator_shown`) and is not hidden again until one of its streams probes healthy. A run that would hide more than `outage_guard_percent` of the channels it checked (in scope, with streams) hides none and raises a warning notification plus an `auto_hide_guard` journal row. Journal rows (category `channel`): `auto_hide` (with `channel_number` and per-stream verdicts), `auto_show`, `auto_hide_override`, `auto_hide_override_clear`, `auto_hide_released` (the channel was deleted, its uuid changed, or it was hidden again by hand after an override), `auto_hide_guard`.

| Endpoint | Description |
|-|-|
| `GET /api/channel-health-visibility/settings` | `{"enabled", "broken_flags", "outage_guard_percent", "available_flags", "support": {"supported", "reason", "dispatcharr_version", "min_dispatcharr_version"}}`. Defaults: off, `["black_screen", "low_fps"]`, 25. `support` is the Dispatcharr 0.25 gate; an unreadable version counts as unsupported, with the reason |
| `PATCH /api/channel-health-visibility/settings` | Body: any of `enabled` (bool), `broken_flags` (subset of `black_screen`, `low_fps`, `low_bitrate`), `outage_guard_percent` (integer 1-100). Any other field is refused by name (`422`), for every caller. `enabled: true` is refused (`409`, nothing saved) when Dispatcharr cannot hide channels. Admin-only; journaled (category `settings`). Stored in `settings.json`, so backups carry it |
| `GET /api/channel-health-visibility/preview` | What a complete run over every group would do now, by each stream's latest result. Changes nothing. `would_hide`, `blocked_by_guard`, `would_show`, `overrides_kept`, `overrides_cleared`, `hidden_by_hand`, `pending_reconcile` (each entry `{channel_id, channel_name, channel_number, channel_group_id, reason, streams: [{stream_id, verdict, reason}]}`) and `guard: {checked, would_hide, share_percent, threshold_percent, blocked}`. `503` when Dispatcharr's channels cannot be read |
| `GET /api/channel-health-visibility/channels` | `{"channels": [...]}`: ECM's rows (`channel_id`, `channel_uuid`, `channel_name`, `channel_number` at hide time, `state`: `hiding`/`hidden`/`operator_shown`, `reason`, `evidence`, timestamps) |
| `POST /api/channel-health-visibility/channels/{id}/show` | Show a channel ECM hid and record the override (`operator_shown`). `404` for a channel ECM did not hide (hidden by hand), `409` before Dispatcharr 0.25. Admin-only; journaled (`auto_hide_override`) |

All five are on the MCP allow-list and no field is refused to the MCP key (`get_auto_hide_settings`, `update_auto_hide_settings`, `preview_auto_hide`, `list_auto_hidden_channels`, `show_auto_hidden_channel`). The `auto_hidden_channels` table is in the standard backup artifact.

## Channel Merges (Stream Deduplication)

The `/api/channel-merges/*` family is the API surface for the v0.17.1 interactive stream-to-channel deduplication feature (ADR-008). It exposes the pending merges queue, the synchronous candidate lookup, and the accept/dismiss decision endpoints.

See [`docs/user_guide/channels-streams/stream-dedup.md`](user_guide/channels-streams/stream-dedup.md) for the operator-facing workflow.

| Endpoint | Description |
|-|-|
| `GET /api/channel-merges/candidates` | Synchronous candidate lookup: find the best matching channel for an incoming stream name |
| `GET /api/channel-merges` | List pending (or resolved) merge rows, paginated |
| `GET /api/channel-merges/snapshot` | Read one coherent, bounded snapshot of the complete pending queue |
| `POST /api/channel-merges/{id}/accept` | Accept the dedup candidate: merge the stream into the candidate channel |
| `POST /api/channel-merges/{id}/dismiss` | Dismiss the dedup candidate: signal that a new channel should be created |

All endpoints require JWT Bearer token authentication. `GET /api/channel-merges` requires `RequireAuthIfEnabled`. The candidate lookup, complete snapshot, and `POST` mutation endpoints require `RequireAdminIfEnabled`.

---

### `GET /api/channel-merges/candidates`

Synchronous lookup: given an incoming stream name and optional group scope, returns the best matching candidate channel from Dispatcharr. Used by the interactive drag-drop and "Add Stream" surfaces to decide whether to show the dedup modal.

**Query parameters:**

| Parameter | Type | Required | Description |
|-|-|-|-|
| `stream_name` | string | Yes | The incoming stream name to score against existing channels |
| `group_id` | integer | No | Dispatcharr group ID; restricts the candidate pool to channels in this group |
| `page` | integer | No | Page number (default: 1) |
| `page_size` | integer | No | Results per page (default: 50) |

ECM fetches channels from Dispatcharr, runs them through the dedup matcher with the operator-configured `dedup_threshold` (clamped to the ADR-008 §D2 hard floor of 60%), and returns the top-1 candidate or an empty list if no candidate meets the threshold.

**Response: `200 OK`**

```json
{
  "stream_name": "ESPN HD",
  "candidates": [
    {
      "channel_id": "a1b2c3d4-e5f6-...",
      "channel_name": "ESPN",
      "confidence": 0.87
    }
  ],
  "total": 1,
  "page": 1,
  "page_size": 50,
  "total_pages": 1
}
```

`candidates` contains at most one entry: the best match above the threshold. An empty `candidates` list means no channel met the threshold; the caller should proceed with creating a new channel. Confidence is expressed as a decimal (0.0–1.0); the configured `dedup_threshold` is the minimum value that will appear.

**Metric emitted:** `ecm_dedup_candidate_lookup_duration_seconds` Histogram (SLO-10a).

**Example:**

```bash
curl -X GET "http://localhost:6100/api/channel-merges/candidates?stream_name=ESPN+HD&group_id=12" \
  -H "Authorization: Bearer TOKEN"
```

---

### `GET /api/channel-merges`

Returns the paginated list of channel merge rows. Use the `status` query parameter to view the live queue (`pending`), accepted rows (`merged`), or dismissed rows (`dismissed`).

**Query parameters:**

| Parameter | Type | Required | Description |
|-|-|-|-|
| `status` | string | No | Filter by row state: `pending` (default), `merged`, or `dismissed` |
| `group_id` | integer | No | Filter by Dispatcharr group ID |
| `page` | integer | No | Page number (default: 1) |
| `page_size` | integer | No | Results per page (default: 50) |

**Response: `200 OK`**

```json
{
  "merges": [
    {
      "id": 42,
      "stream_name": "ESPN HD",
      "group_id": 12,
      "candidate_channel_id": "a1b2c3d4-e5f6-...",
      "confidence": 0.87,
      "status": "pending",
      "trigger_context": "m3u_refresh",
      "created_at": 1747497600000,
      "resolved_at": null,
      "resolution_source": null,
      "unapplied_reason": null
    }
  ],
  "total": 1,
  "page": 1,
  "page_size": 50,
  "total_pages": 1
}
```

`trigger_context` is one of `drag_drop`, `add_stream`, `m3u_refresh`, `mcp_tool`. `created_at` and `resolved_at` are epoch milliseconds (UTC). Terminal-state rows (`merged`, `dismissed`) have `resolved_at` populated and `resolution_source` set to `operator`, `auto`, `bulk_m3u_hook`, or `mcp_tool`.

**`unapplied_reason` (str | null) is how a `pending` row says it has already been accepted once.** It carries, in operator-actionable prose, why the last accept on that row could not be applied to Dispatcharr; `null` means no accept on this row has failed to apply. A row with `status: "pending"` **and** a non-null `unapplied_reason` is a merge the operator accepted that ECM could not carry out: it stays in the queue on purpose, `resolved_at` and `resolution_source` stay `null` because the row never left, and re-accepting it is an ordinary accept rather than an idempotent replay. A retry that lands clears the column. See [`POST /api/channel-merges/{id}/accept`](#post-apichannel-mergesidaccept) for how the flag is set and cleared. A client that renders the queue should treat it as a per-row flag, not as a fourth `status` value: `status` still takes exactly `pending`, `merged`, `dismissed`.

---

### `GET /api/channel-merges/snapshot`

Returns one deterministic snapshot of the complete `pending` queue for Select
all, selected Refresh, and queue-wide confirmation. The route is read-only but
**requires admin authorization** because it exposes the complete destructive
action target set. Optional `group_id` scopes the snapshot to pending records
in one channel group, matching the list endpoint's group filter. Clients must
forward the active list scope so a bulk action cannot target another group.

The database record set is read by one ordered query (`created_at DESC`,
`id DESC`). Candidate name, number, and group enrichment follows the paginated
list serializer; unresolved candidates retain their ID and return null
enrichment fields.

**Response: `200 OK`**

```json
{
  "merges": [
    {
      "id": 42,
      "stream_name": "ESPN HD",
      "group_id": 12,
      "candidate_channel_id": "a1b2c3d4-e5f6-...",
      "candidate_channel_name": "ESPN",
      "candidate_channel_number": 101,
      "candidate_channel_group_name": "Sports",
      "confidence": 0.87,
      "status": "pending",
      "trigger_context": "m3u_refresh",
      "created_at": 1747497600000,
      "resolved_at": null,
      "resolution_source": null,
      "unapplied_reason": null
    }
  ],
  "total": 1
}
```

`unapplied_reason` carries the same meaning here as on the paginated list: a non-null value on a `pending` row marks a merge the operator already accepted that ECM could not apply. Because the snapshot is what a bulk action targets, those rows are in the target set like any other pending row, and re-accepting one is a retry.

The safety ceiling is 20,000 pending records. If the queue exceeds it, ECM
returns **`409 Conflict`** with `detail` stating the limit and that nothing was
changed; it never returns a partial snapshot.

---

### `POST /api/channel-merges/{id}/accept`

Accept the dedup candidate: merge the incoming stream into the candidate channel in Dispatcharr. Writes an audit row to `pending_merge_journal` (ADR-008 §D6). The `id` is the `pending_merges.id` integer from the list endpoint.

**Authentication:** `RequireAdminIfEnabled`

**Path parameter:** `id` (integer), the pending merge row ID.

**Request body:** none.

**Response: `200 OK`**, flat outcome envelope.

```json
{
  "merged_into_channel_id": "a1b2c3d4-e5f6-...",
  "journal_entry_id": 307,
  "source_stream_id": "s9k2m1p7-...",
  "confidence": 0.87,
  "status": "merged",
  "dispatcharr_updated": true,
  "unapplied_reason": null,
  "journal_rows_unwritten": 0
}
```

The same envelope for an accept ECM could not apply. Note `status`, which is the queue row's real state and not a constant:

```json
{
  "merged_into_channel_id": "a1b2c3d4-e5f6-...",
  "journal_entry_id": 308,
  "source_stream_id": "ESPN HD",
  "confidence": 0.87,
  "status": "pending",
  "dispatcharr_updated": false,
  "unapplied_reason": "No Dispatcharr stream is named \"ESPN HD\", so this merge was recorded but NOT applied upstream. The stream may have been renamed or removed since it was queued.",
  "journal_rows_unwritten": 0
}
```

`source_stream_id` is the resolved Dispatcharr stream ID when the name lookup is unambiguous; falls back to the raw `stream_name` string when the lookup is ambiguous (audit-first contract per ADR-008 §D6). `journal_entry_id` is the `pending_merge_journal` row ID.

#### `status` describes the queue row, and it is not a constant

This is the distinction the whole envelope turns on. `status` is the `pending_merges` row's own state machine (§D3), **not a claim that Dispatcharr was updated**. Until bead `enhancedchannelmanager-i5ic0` it was hardcoded to `merged` and was the only outcome field the response carried, so an accept whose stream-name lookup matched nothing at all returned exactly the same body as one that added the stream. Four fields now carry the outcome, and `status` is one of them.

| Field | Type | Meaning |
|-|-|-|
| `status` | `"merged"` \| `"pending"` | The queue row's state after this request. `"merged"` when the merge was applied and the row left the queue; `"pending"` when ECM could not apply it and the row stayed |
| `dispatcharr_updated` | bool \| null | Whether the candidate channel ends this request holding the stream |
| `unapplied_reason` | str \| null | Operator-actionable prose for anything other than a clean apply. `null` when applied |
| `journal_rows_unwritten` | int | Operator-journal rows this request could not write. Always present |

**`dispatcharr_updated` is three-valued, and `!== false` is not a test for success:**

- **`true`** means the channel holds the stream. This covers both the case where this call sent the PATCH and the case where the stream was already on the channel, because the requested end state holds either way. Only the first writes a journal row; nothing changed in the second, so there is nothing to trace.
- **`false`** means no upstream write happened. Five paths reach it: the lookup matched nothing, it matched several streams, it matched exactly one that carries no usable id, the lookup itself failed, or the search filled its single page. That last one is the subtle one. **A truncated search cannot establish uniqueness even when exactly one exact match is visible on the page it saw**, because further matches may sit on pages nobody asked for, and adding one of several possible streams is not the merge that was requested.
- **`null`** means an idempotent replay: the row was already `merged`, so this request made no Dispatcharr call and has **no evidence either way** about what the original one did. Reporting `true` there would be the same false success claim one branch over. `unapplied_reason` on this path says so and points at the journal against the candidate channel.

**The three values map one-to-one onto the queue state** (PO decision 2026-08-16), rather than varying independently of it:

| `dispatcharr_updated` | `status` | `pending_merges.unapplied_reason` | What the row did |
|-|-|-|-|
| `true` | `"merged"` | cleared | Left the queue. `resolved_at` and `resolution_source` are set |
| `false` | `"pending"` | set to the same prose the response carries | Stayed in the queue, flagged. `resolved_at` and `resolution_source` stay `null` |
| `null` | `"merged"` | untouched | Nothing. This request only replayed an earlier one |

Read the table in both directions. A row deliberately still queued can never answer `null`, because **only an already-terminal row produces a replay**; that is what keeps "this request obtained no upstream evidence" and "still queued on purpose" from collapsing into one value.

A `dispatcharr_updated` of `false` or `null` still returns `200`. Nothing failed: the request succeeded and was recorded. What did not happen is the upstream write, and only the caller can finish it.

**Finding these afterwards.** A merge ECM could not apply **keeps its queue row**, so a `status=pending` reload returns it with `unapplied_reason` populated, and the ECM UI flags it in place as **Not applied**. Re-accepting it is the retry. The outcome is *also* recorded in the operator-facing Journal alongside `pending_merge_journal`, so it survives the row being resolved later: an accept that did not apply writes a `merge_unapplied` row under the **Channel** category naming the stream, the channel and the reason, with `after_value.pending_merge_status` recording the queue state that outcome left behind. See [Stream Deduplication](user_guide/channels-streams/stream-dedup.md#what-happens-when-a-merge-is-recorded-but-not-applied).

**Idempotency, and what is not idempotent.** This endpoint is idempotent on the `merged` terminal state: calling `/accept` on a row already in `merged` returns `200` with the prior outcome envelope, and `dispatcharr_updated: null`. **A flagged `pending` row is not terminal, so calling `/accept` on it is a real retry, not a replay.** It re-runs the stream lookup, may send the PATCH, and clears `unapplied_reason` if it lands. A client that treated any second accept as a no-op would skip the one call that finishes the work. Calling `/accept` on a `dismissed` row returns `409 INVALID_STATE`.

**Metric note for operators scraping Prometheus.** An accept ECM could not apply increments `ecm_dedup_merge_requests_total{status="unapplied"}`, a label value added with the same PO decision. It is deliberately not counted as `success`, because SLI-10b counts terminal transitions out of the queue and a flagged row makes none. See [`docs/sre/slos.md`](sre/slos.md) SLO-10.

**Audit fields:** the `pending_merge_journal` row records `actor_token_id` (the JWT session's underlying API token ID), `action_type='merge_confirmed'`, `trigger_context` carried from the queue row, and `confidence_score` captured at action time.

**Error responses:**

| Status | Code | Description | When |
|-|-|-|-|
| 404 | `TARGET_NOT_FOUND` | Candidate channel no longer exists in Dispatcharr | The candidate channel was deleted after the pending row was queued; dismiss this row and re-run the original trigger |
| 409 | `INVALID_STATE` | Row is in a terminal state that cannot accept this transition | Calling `/accept` on a `dismissed` row |

**Example:**

```bash
curl -X POST "http://localhost:6100/api/channel-merges/42/accept" \
  -H "Authorization: Bearer TOKEN"
```

---

### `POST /api/channel-merges/{id}/dismiss`

Dismiss the dedup candidate: signal that a new channel should be created for this stream. Writes an audit row to `pending_merge_journal`. Does not call Dispatcharr. This is a pure ECM-side state flip.

**Authentication:** `RequireAdminIfEnabled`

**Path parameter:** `id` (integer), the pending merge row ID.

**Request body:** none.

**Response: `200 OK`**, flat outcome envelope.

```json
{
  "journal_entry_id": 308,
  "status": "dismissed"
}
```

This endpoint is **idempotent** on the `dismissed` terminal state: calling `/dismiss` on a row already in `dismissed` returns `200`. Calling `/dismiss` on a `merged` row returns `409 INVALID_STATE`.

**Error responses:**

| Status | Code | Description | When |
|-|-|-|-|
| 404 | Not Found | Row ID does not exist | Invalid or already-purged row ID |
| 409 | `INVALID_STATE` | Row is in a terminal state that cannot accept this transition | Calling `/dismiss` on a `merged` row |

**Example:**

```bash
curl -X POST "http://localhost:6100/api/channel-merges/42/dismiss" \
  -H "Authorization: Bearer TOKEN"
```

---

### Error codes

| Code | HTTP status | Description |
|-|-|-|
| `TARGET_NOT_FOUND` | 404 | The candidate channel no longer exists in Dispatcharr. The operator path is to dismiss this pending merge row and re-run the original trigger (drag-drop, Add Stream, or M3U refresh). The refreshed run will find a current candidate if one exists, or fall through to new-channel creation if none does. |
| `INVALID_STATE` | 409 | The row is already in a terminal state that makes the requested transition invalid: `/accept` on a `dismissed` row, or `/dismiss` on a `merged` row. Both terminal states are idempotent for their own action (accept-on-merged → 200 with prior envelope; dismiss-on-dismissed → 200). |

---

## Profile Conflict Reviews

The `/api/profile-conflict-reviews/*` family is the human-operated queue for
effective channel groups whose participating M3U source rows disagree about
`channel_profile_ids`. While a review is pending, channel-profile membership is
frozen. Review evidence includes the effective target, every participating
source group/account (including unset selections), and the normalized profile
names and IDs used by the durable fingerprint.

| Endpoint | Description |
|-|-|
| `GET /api/profile-conflict-reviews` | List reviews by `status`: `pending` (default), `accepted`, or `superseded`. The default queue also includes accepted choices whose source-row convergence or operator audit is still pending. |
| `POST /api/profile-conflict-reviews/{review_id}/accept` | Persist one opaque `choice_key`, then harmonize only divergent participating source rows. A saved partial choice is final and retryable. |

Both routes use `RequireHumanAdminForOperatorDecision`: an authenticated human
admin is always required, even when general authentication is disabled or the
instance has no existing operator identity. Public MCP keys and the private MCP
sidecar credential are refused.
The POST is forwarded from the HTTPS subprocess to the authoritative main
process so all accepts share the same effective-group lock.

### `GET /api/profile-conflict-reviews`

Query parameter `status` defaults to `pending`. Invalid values return `400`.
The response is `{reviews, total}`. Each record carries its durable state and a
typed `evidence` object. If an old/corrupt stored evidence snapshot cannot be
decoded, ECM returns a safe target fallback with `choices: []` rather than a
malformed response.

### `POST /api/profile-conflict-reviews/{review_id}/accept`

Request body:

```json
{"choice_key": "opaque-sha256-choice-key"}
```

Response:

```json
{
  "status": "accepted",
  "applied": true,
  "updated_account_ids": [2],
  "failed_account_ids": [],
  "retry_error": null
}
```

`applied: false` means the decision is durable but at least one source account
or the operator audit still needs retry. Re-submit the same choice or let the
scheduled reconcile retry it. A different choice after acceptance returns
`422`; a changed/superseded conflict returns `409`; an unknown ID returns `404`.

---

## Event Sync Reviews

The `/api/event-sync-reviews/*` family (bead ti939.3.2) is the review queue for ambiguous Event Sync matches: ambiguous-band scores and contested ties enqueue here instead of being silently skipped. Rows key on **content fingerprints**: `(rule_id, provider_id, stream_name_hash, event_key)`, never channel/stream IDs, so decisions survive Dispatcharr refreshes and re-apply on every future run. Feature guide: [`docs/event_sync.md`](event_sync.md) → "Reviewing ambiguous matches"; fingerprint semantics: `backend/services/event_sync_review.py`.

| Endpoint | Description |
|-|-|
| `GET /api/event-sync-reviews` | Paginated list. Query: `status` (`pending` default \| `accepted` \| `rejected` \| `superseded`), `rule_id`, `page`, `page_size` (≤200). Rows carry the fingerprint columns, state-machine fields, and a parsed display-only `evidence` snapshot (both raw names, parsed titles/starts, score/band/team-verdict/time-delta, snapshot ids). `RequireAuthIfEnabled`. |
| `POST /api/event-sync-reviews/bulk-discard` | Delete only the selected pending review rows. Body: `{ "review_ids": [12, 19] }`, with 1-200 unique strict positive signed 64-bit integer IDs. The deletion and its `review_bulk_discard` audit row commit together or both roll back. Response: `{requested_ids, discarded_ids, missing_ids, not_pending_ids}`; IDs concurrently removed are reported as missing, while IDs accepted/rejected/superseded before deletion are reported as not pending and retained. No Dispatcharr stream is detached and no terminal decision is removed. `RequireAdminIfEnabled`. |
| `POST /api/event-sync-reviews/{id}/accept` | Accept a pairing: records the durable fingerprint decision (future runs auto-attach it), supersedes sibling pending pairings for the same stream fingerprint, then best-effort attaches immediately. Snapshot channel/stream ids are re-verified against live Dispatcharr (channel name must still parse to the row's `event_key`; stream name must still hash to `stream_name_hash`), and a failed verification defers the attach to the next run (`attach_deferred_reason`). Response: `{status: "accepted", attached, already_attached, attach_deferred_reason, superseded_siblings}`. Idempotent on `accepted`; `409` on `rejected`/`superseded`; `404` if missing. `RequireAdminIfEnabled`. |
| `POST /api/event-sync-reviews/{id}/reject` | Reject a pairing: durable fingerprint suppression. Future runs neither attach nor re-ask. No Dispatcharr call. Response: `{status: "rejected"}`. Idempotent on `rejected`; `409` on `accepted`/`superseded`. `RequireAdminIfEnabled`. |

Audit: accepts/rejects write `journal_entries` rows (category `event_sync`, action `review_accept`/`review_reject`); bulk discard writes `review_bulk_discard` with the exact outcome ID sets; an immediate attach writes the standard `merge_stream` entry with `after_value.match.attach_source = "review_queue"` (threshold attaches carry `"threshold"`), keeping queue-driven attaches distinguishable and covered by the journal-driven surgical unmerge.

---

## Event Sync Exclusions

The `/api/event-sync-exclusions/*` family (bead ti939.3.5) is the operator "never attach this pairing" surface: a durable standing order the shared resolver (`backend/services/event_sync_resolver.py`) filters out on **every** future run and preview, before the attach band is even honored. It closes the loop a stateless recompute otherwise can't: a false-positive attach the operator manually detaches would keep re-attaching on every subsequent run. Rows key on the same **content fingerprint** as review rows: `(rule_id, provider_id, stream_name_hash, event_key)`, never channel/stream IDs, so an exclusion survives Dispatcharr refreshes and stream-ID churn. An exclusion **outranks** a prior review-queue accept for the same fingerprint. Feature guide: [`docs/event_sync.md`](event_sync.md) → "Never-attach exclusions"; fingerprint semantics: `backend/services/event_sync_review.py`.

| Endpoint | Description |
|-|-|
| `GET /api/event-sync-exclusions` | Paginated list, newest first. Query: `rule_id` (optional filter), `page`, `page_size` (≤200, `400` if out of range). Rows carry the fingerprint columns plus a parsed display-only `evidence` snapshot. `RequireAuthIfEnabled`. |
| `POST /api/event-sync-exclusions` | Create a standing exclusion from the fingerprint components (body shape below). **Idempotent on the fingerprint**: a repeat POST for an already-excluded pairing returns the existing row (`already_existed: true`) rather than creating a duplicate, and refreshes the stored `note` if a new one is supplied. `404` if `rule_id` doesn't reference an existing rule. `RequireAdminIfEnabled`. |
| `DELETE /api/event-sync-exclusions/{id}` | Remove the standing order. The pairing becomes matchable again on the next run/preview. The delete itself re-attaches nothing (the idempotent run is the applier, same posture as a review-queue accept). Answers `200` with `{"journalRowsUnwritten": n}` (it was `204` before bead hjtln.7). `404` if the id doesn't exist. `RequireAdminIfEnabled`. |

### `POST /api/event-sync-exclusions`: fingerprint body shape

```json
{
  "rule_id": 12,
  "provider_id": 7,
  "stream_name_hash": "5f2c1a...e91a",
  "event_key": "mercury vs. aces|2026-07-11T22:00:00+00:00",
  "note": "Wrong venue, provider always mislabels this slot",
  "evidence": {
    "stream_name": "Peacock 14: Mercury vs. Aces @ 11 Jul 06:00 PM ET",
    "master_channel_name": "Mercury vs. Aces",
    "rule_name": "Live Events (multi-provider)",
    "provider": "Provider B"
  }
}
```

| Field | Type | Required | Description |
|-|-|-|-|
| `rule_id` | integer | Yes | The owning event_sync rule. Must reference an existing `ChannelPipelineRule` (`404` otherwise). |
| `provider_id` | integer (≥0) | Yes | The secondary stream's M3U account id: `0` is the documented unknown-provider sentinel. |
| `stream_name_hash` | string | Yes | SHA-256 hex of the secondary stream's LOCALS-cleaned raw name (`services.dedup_matcher.clean_name`). Copy it verbatim from a review row or a preview candidate; do not compute it client-side. |
| `event_key` | string | Yes | The master side's parsed event identity: `<LOCALS-cleaned parsed title>\|<parsed start as UTC ISO-8601>`. |
| `note` | string, ≤2000 chars | No | Free-text operator annotation ("why never"). |
| `evidence` | object | No | Display-only snapshot (raw names etc.) for the exclusions-list UI. Never identity-authoritative; never re-verified against Dispatcharr. |

The four fingerprint fields are never derived from channel/stream IDs. They're supplied verbatim, exactly as they appear on a review-queue row (`GET /api/event-sync-reviews`) or a preview response's candidate context.

**Response: `200 OK`**, `EventSyncExclusionRecord`:

```json
{
  "id": 4,
  "rule_id": 12,
  "provider_id": 7,
  "stream_name_hash": "5f2c1a...e91a",
  "event_key": "mercury vs. aces|2026-07-11T22:00:00+00:00",
  "created_at": 1752278400000,
  "note": "Wrong venue, provider always mislabels this slot",
  "evidence": { "stream_name": "...", "master_channel_name": "...", "rule_name": "...", "provider": "..." },
  "already_existed": false
}
```

`GET /api/event-sync-exclusions` wraps rows in the standard paginated envelope: `{exclusions: [EventSyncExclusionRecord, ...], total, page, page_size, total_pages}`.

Audit: create/delete write `journal_entries` rows (category `event_sync`, action `exclusion_create` / `exclusion_delete`).

**Example:**

```bash
curl -X POST "http://localhost:6100/api/event-sync-exclusions" \
  -H "Authorization: Bearer TOKEN" -H "Content-Type: application/json" \
  -d '{"rule_id": 12, "provider_id": 7, "stream_name_hash": "5f2c1a...e91a", "event_key": "mercury vs. aces|2026-07-11T22:00:00+00:00"}'
```

MCP mirror: `list_event_sync_exclusions` / `create_event_sync_exclusion` / `delete_event_sync_exclusion` (`mcp-server/tools/event_sync_exclusions.py`). Delete is two-step (`confirm=False` previews, `confirm=True` removes), mirroring other MCP delete tools.

---

## Logos

| Endpoint | Description |
|-|-|
| `GET /api/channels/logos` | List logos (paginated, searchable) |
| `GET /api/channels/logos/{id}` | Get a single logo |
| `POST /api/channels/logos` | Create logo from URL |
| `POST /api/channels/logos/upload` | Upload logo image file |
| `PATCH /api/channels/logos/{id}` | Update logo |
| `DELETE /api/channels/logos/{id}` | Delete logo |

## Streams

| Endpoint | Description |
|-|-|
| `GET /api/streams` | List streams (paginated, searchable, filterable) |
| `POST /api/streams/by-ids` | Get streams by specific IDs |
| `GET /api/stream-groups` | List stream groups with stream counts |
| `GET /api/streams/radio-support` | Whether the connected Dispatcharr can mark channels and streams as radio (`radio: {supported, reason, ...}`), and the text ECM shows for a provider stream (`provider_stream_reason`). Read-only |
| `PATCH /api/streams/{id}/radio` | Mark a **custom** stream as radio, or not. Body `{"is_radio": true}`; see below |

### `PATCH /api/streams/{id}/radio`

Bead `enhancedchannelmanager-svpj0`. Admin-only when authentication is enabled; the MCP service key may call it (`set_stream_radio`).

| Status | When |
|-|-|
| `200` | The stream was updated. The body is the Dispatcharr stream without `url` and `stream_hash`. A Journal row records the old and new flag. |
| `409` | The connected Dispatcharr is older than 0.32, or the stream is a **provider** stream (`is_custom` false). Dispatcharr resets a provider stream's flag from the provider on every M3U refresh, so ECM refuses the change and the detail says to mark the channel as radio instead. Nothing is written. |
| `422` | `is_radio` is missing or not a JSON boolean, or the body carries any other field (named in the detail). Nothing is read or written. |

Dispatcharr writes `radio="true"` for a channel whose effective flag is true in its M3U output, and lists it as `radio_streams` in its XC API.

## M3U

| Endpoint | Description |
|-|-|
| `GET /api/m3u/accounts/{id}` | Get M3U account details |
| `GET /api/m3u/accounts/{id}/stream-metadata` | Get stream metadata (tvg-id mappings) |
| `POST /api/m3u/accounts` | Create M3U account |
| `PUT /api/m3u/accounts/{id}` | Update M3U account (full) |
| `PATCH /api/m3u/accounts/{id}` | Partially update M3U account |
| `GET /api/m3u/accounts/{id}/delete-preview` | What deleting the account also removes (below). Read-only |
| `GET /api/m3u/account-options` | What this Dispatcharr supports for M3U accounts: stream identity fields and account info refresh (below). Read-only |
| `PUT /api/m3u/accounts/{id}/hash-key` | Change only which fields identify the account's streams (below). Admin-only; the MCP key may call it |
| `GET /api/m3u/provider-account-info` | Expiry and connection limits per Xtream Codes profile, allow-listed fields only (below). Admin-only |
| `POST /api/m3u/accounts/{id}/profiles/{pid}/refresh-account-info` | Ask the provider for one profile's account info now (below). Admin-only |
| `DELETE /api/m3u/accounts/{id}` | Delete M3U account |
| `POST /api/m3u/upload` | Upload M3U file. Admin-only when auth is enabled (bead f88y3.8); request body bounded at 512 MiB |
| `POST /api/m3u/refresh` | Refresh all active M3U accounts |
| `POST /api/m3u/refresh/{id}` | Refresh a single M3U account |
| `POST /api/m3u/accounts/{id}/refresh-vod` | Refresh VOD content (XtreamCodes) |
| `GET /api/m3u/accounts/{id}/filters` | List filters for an account |
| `POST /api/m3u/accounts/{id}/filters` | Create filter for an account |
| `PUT /api/m3u/accounts/{id}/filters/{fid}` | Update a filter |
| `DELETE /api/m3u/accounts/{id}/filters/{fid}` | Delete a filter |
| `GET /api/m3u/accounts/{id}/profiles/` | List profiles for an account |
| `POST /api/m3u/accounts/{id}/profiles/` | Create profile for an account |
| `GET /api/m3u/accounts/{id}/profiles/{pid}/` | Get a specific profile |
| `PATCH /api/m3u/accounts/{id}/profiles/{pid}/` | Update a profile |
| `DELETE /api/m3u/accounts/{id}/profiles/{pid}/` | Delete a profile |
| `PATCH /api/m3u/accounts/{id}/group-settings` | Update group settings for an account. Since GH #720 Part B this also performs downstream **channel-profile reconcile** for every edited group that carries a `custom_properties.channel_profile_ids` selection: the group's channels are made members of EXACTLY the selected profiles (subtractive, one bulk write per profile). Best-effort: a reconcile failure NEVER fails the PATCH. Guardrails: an absent/empty selection is a **no-op** (ECM stops managing that group's profiles and leaves memberships unchanged, never "disable everywhere"); a fully-stale selection (all selected profiles deleted) leaves channels untouched; a universe-fetch failure degrades to enable-only. Selection is **enforced globally per channel-group**: on save the selection is PROPAGATED (cascade-written) to every M3U account row carrying that channel-group so it takes effect regardless of which account it was made on. The primary write + sibling cascade are serialized under a per-effective-group lock **within the process** (single-operator assumption). When a TLS request subprocess is running it forwards exactly the lock-participating paths (this save's cascade, the single-account M3U refresh, the Channel Pipeline / Auto-Create run endpoints and their `/api/auto-creation` alias, and every background task run AND cancel) to the main process so main stays the sole writer of those paths; the forward imposes no timeout ceiling (main's request-timeout budget is authoritative, so a long task run is not cut to a false error). Direct channel-profile membership endpoints are NOT part of this forwarding (separate pre-existing concern, bead `nq3ed`). The cascade is a sequence of independent remote PATCHes (not one atomic transaction); an incomplete propagation is surfaced (named accounts) and the every-pass normalize converges non-empty divergence. **CLEAR ordering:** clearing a selection first reads a FRESH account list under the lock (if that read is unavailable, malformed, empty, or omits the account being edited the clear FAILS CLOSED with zero writes; it never clears the authoritative primary on an unverified/incomplete enumeration, which could otherwise strand real siblings that resurrect the selection on the next sweep), then clears the sibling rows and the authoritative primary last. If any sibling clear fails the whole clear ABORTS before the primary is touched (prior selection preserved, no resurrection). A partial clear (some siblings cleared before one failed) reports the TRUTHFUL outcome: the 503 detail names both the cleared and the failed accounts, and the accounts that ACTUALLY changed are journaled so the operator can re-save to complete. If every sibling clears but Dispatcharr then rejects the primary's own write (bead `enhancedchannelmanager-tkx0i`), the response keeps that rejection's status and reason under "Dispatcharr errors" (a 5xx, network or ECM-internal fault answers 503) and its detail adds the accounts already cleared, by name; those accounts are journaled the same way. The primary is still cleared last, so it keeps its selection. A collapse resolves a defensive winner for legacy rows (precedence: `auto_channel_sync` ON, then a row that HAS a selection, then lowest `m3u_account_id`) and flags a residual conflict. Channels set by a Channel Pipeline `assign_channel_profile` rule are excluded until that rule is disabled/deleted (ownership handoff). **Response envelope:** a healthy/field-only save returns **200** with `ecm_profile_apply: [{status, group_id, failed_profile_ids, conflict, error, ...}]` per group (`status` ∈ `no_selection`, `no_channels`, `stale_selection`, `reconciled`, `partial_failure`, `degraded`, `error`) so the UI can warn on an incomplete apply. The two failure classes are distinct by status: a reconcile that fails AFTER the selection was safely written returns **200** with the warning in `ecm_profile_apply` (the save stuck; the sweep retries), whereas a **pre-write safety failure** (the group-settings fetch (lock key) was unavailable, or a CLEAR could not read a valid account list / aborted before the primary write) is NOT written and returns **HTTP 503** with `{detail: "…NOT saved…/…NOT fully cleared… retry"}` (naming affected accounts), so it never reads as success. Non-integer `channel_profile_ids` are rejected with **422**. |
| `POST /api/m3u/accounts/{id}/group-auto-sync-toggle` | Guided-setup toggle of ONE group's `auto_channel_sync` (bead ti939.3.4). Admin-gated; body `{channel_group_id, auto_channel_sync, confirm: true}`: `confirm: true` is REQUIRED (400 otherwise; the toggle is an explicit operator action, never a side effect). Journaled per toggle; snapshot restore does NOT revert Dispatcharr group settings. The journal entry is the recovery breadcrumb. See `docs/event_sync.md`. |
| `GET /api/m3u/accounts/{id}/changes` | Get change history for an account |
| `GET /api/m3u/snapshots` | List M3U snapshots |
| `GET /api/m3u/server-groups` | List server groups |
| `POST /api/m3u/server-groups` | Create server group |
| `PATCH /api/m3u/server-groups/{id}` | Update server group |
| `DELETE /api/m3u/server-groups/{id}` | Delete server group |

**Authorization (bead `enhancedchannelmanager-f88y3.10`):** every route above that writes (account create, update, patch and delete, the three refresh triggers, filter, profile and server-group create, update and delete, group-settings, the upload and the auto-sync toggle) requires an admin when authentication is enabled: an anonymous caller gets `401` and an authenticated non-admin gets `403` `Admin access required`. The reads stay open to any authenticated caller. The MCP service principal passes the gate; its capability matrix admits it only to the two refresh triggers and group-settings, and keeps account create, patch and delete human-only. With `require_auth` false nothing changes. The same refresh is also admin-only through the `m3u_refresh` task (`POST /api/tasks/m3u_refresh/run`, `/cancel`, `PATCH /api/tasks/m3u_refresh` and its schedule writes; the MCP principal passes) and through `POST /api/stream-stats/probe/all`. Every task route is admin-only since bead `enhancedchannelmanager-vrjwg`, and `probe/all` since bead `-5k016` (see [Who may write](#who-may-write)). Before then, a `stream_probe` run, schedule, schedule update or `PATCH /api/tasks/stream_probe` a non-admin made got `requested_by_non_admin: true` in its parameters, and `probe/all` skipped the pre-probe refresh for a non-admin. Bead 5k016 removed both, because a non-admin can no longer reach those routes. The task still honours the flag on a schedule or config stamped earlier: that run skips the refresh and reports `m3u_refresh_skipped` with a reason in its result details. An admin's schedule create or update that sends `parameters` without the flag stores them as sent, which clears it.

**Filter, profile and server-group request bodies (bead `enhancedchannelmanager-2vqp5`):** the filter create and update, profile create and update, and server-group create and update routes take a JSON object. A body that is not valid JSON, is not an object, or gives a known field the wrong type (`filter_type`, `regex_pattern`, `search_pattern`, `replace_pattern` and `name` strings; `exclude` and `is_active` booleans; `order` and `max_streams` integers; `custom_properties` an object; `account_ids` a list of integers) answers **422** naming the field, and nothing is sent to Dispatcharr. These used to answer 500. Every field is optional at ECM: only the keys you send are forwarded, other fields pass through unchanged, and Dispatcharr still decides which fields a create requires (its rejection answers 400, see "Dispatcharr errors").

**Account and group-settings request bodies (bead `enhancedchannelmanager-j0be1`):** the account create (`POST /api/m3u/accounts`), update (`PUT`) and patch (`PATCH /api/m3u/accounts/{id}`) routes and `PATCH /api/m3u/accounts/{id}/group-settings` take a JSON object in the same way. A body that is not valid JSON, is not an object, or gives a known field the wrong type answers **422** naming the field, and nothing is sent to Dispatcharr; these used to answer 500. Account fields: `name`, `url`, `server_type`, `server_url`, `account_type`, `file_path`, `username` and `password` strings; `server_group`, `max_streams`, `refresh_interval` and `stale_stream_days` integers; `is_active`, `enable_vod` and the three `auto_enable_new_groups_*` flags booleans. Group settings: `group_settings` is a list of objects whose `id` and `channel_group` are integers, `enabled` and `auto_channel_sync` booleans, `auto_sync_channel_start` and `auto_sync_channel_end` numbers, and `custom_properties` an object. Only the keys you send are forwarded and other fields pass through unchanged; the create route still turns `url` into `server_url`, and a non-integer `channel_profile_ids` entry still answers 422 with its own message.

**Delete preview** (bead `enhancedchannelmanager-h7xxj.1`). Deleting an M3U account on Dispatcharr 0.35 also deletes every channel Dispatcharr auto-created from it; channels made by hand are kept, though they lose this account's streams. `DELETE /api/m3u/accounts/{id}` then deletes the account's channel groups that no other M3U account uses (`delete_groups`, default `true`). `GET /api/m3u/accounts/{id}/delete-preview` returns `account_id`, `account_name`, `deletes_orphaned_groups` (`true`) and `auto_created_channels`: `{status, count, sample_names, reason}`. `status` is `counted` (from Dispatcharr's `GET /api/m3u/accounts/{id}/auto-created-channels-count/`; `sample_names` holds at most five names), `unsupported` (Dispatcharr before 0.35, which has no such count) or `unavailable` (the count could not be read, for example a non-admin Dispatcharr login answering 403). Only `counted` carries a `count`; otherwise it is `null` and `reason` says why, so an untaken count is never reported as 0. The count is of auto-created channels only, not of every channel that loses a stream. A missing account is a **404**. The MCP service key may read it; the delete itself stays refused to it.

**Stream identity fields (`hash_key`)** (bead `enhancedchannelmanager-p85z2`, Dispatcharr 0.33 or later). An account's `hash_key` names the fields that identify its streams, comma-separated, from `name`, `url`, `tvg_id`, `m3u_id` and `group`; `null` means Dispatcharr's global default (Settings, `m3u_hash_key`). The account create, `PUT` and `PATCH` routes accept it, and `PUT /api/m3u/accounts/{id}/hash-key` takes a body of exactly `{"hash_key": ...}`: any other key answers **422** naming it, so this route can never reach the account's credentials. An unknown field answers **400** naming it; an empty selection (`""`, `" , "`) answers **400**, since `null` is how to choose the global default. Field order does not matter; a value naming the account's current set is not sent and changes nothing (`changed: false`). A real change is sent to Dispatcharr and journaled with before and after values; the route answers `account_id`, `account_name`, `previous_hash_key`, `hash_key`, `changed`, `rehash_started` and `effect`. A change while Dispatcharr refreshes the account answers **409** and changes nothing; on Dispatcharr before 0.33 any `hash_key` answers **409** with the reason. Effect, measured on Dispatcharr 0.35.1: Dispatcharr rehashes every stream of this account (this account only). Stream ids and channel links stay unless two streams become identical under the new fields: Dispatcharr then merges them, deleting one and moving its channels to the one it keeps. Changing back does not undo a merge (the deleted entry returns on the next refresh as a new stream, in no channel), and it does not remove duplicates between accounts unless `m3u_id` is a field. `GET /api/m3u/account-options` returns `hash_key` (`supported`, `reason`, `dispatcharr_version`, `min_dispatcharr_version`, `fields`, `global_default` and `effect`) and `refresh_account_info` (the same support fields). A backup restore sends the archived `hash_key` in the account create, so it is set before the account's first refresh; field order and `null` versus `""` do not count as drift.

**Provider account info** (bead `enhancedchannelmanager-h7xxj.2`, Xtream Codes accounts, refresh on Dispatcharr 0.35 or later). `GET /api/m3u/provider-account-info` returns `refresh` (support, as above), `expiry_warning_days` (7) and `accounts`: one entry per Xtream Codes account with `account_id`, `account_name`, `is_active` and `profiles`. Each profile carries only `profile_id`, `profile_name`, `is_active`, `is_default`, `refreshed_at`, `provider_status`, `authenticated`, `is_trial`, `expires_at`, `expiry`, `days_until_expiry`, `max_connections` and `active_connections`. The provider's reply also holds the account username and password; ECM never returns, logs or journals them, or the provider URL. `expiry` is `unknown` (the provider never answered), `none` (it answered with no expiry date), `ok`, `soon` (within 7 days) or `expired`; a count the provider did not give is `null`, never 0. The read does not contact the provider. `POST /api/m3u/accounts/{id}/profiles/{pid}/refresh-account-info` asks Dispatcharr to ask the provider now (Dispatcharr's `POST /api/m3u/refresh-account-info/{pid}/` answers 202), waits up to about 8 seconds for the new reply, and returns `status` (`updated`, or `pending` when the reply has not landed), `requested_at`, `account_id`, `account_name` and `profile` (the shape above). It uses one of the provider's connections, so ECM never calls it on page load or on a timer. A standard account answers **400**, a profile not on the account **404**, Dispatcharr before 0.35 **409** with the reason; a refusal from Dispatcharr is not relayed verbatim. Each refresh is journaled without values. Both routes are admin-only; the MCP key may call them.

**The group-settings save answers in ECM's shape** (bead `enhancedchannelmanager-nlea5`). `PATCH /api/m3u/accounts/{id}/group-settings` returns exactly `message` (Dispatcharr's text when it sent a string, else `null`), `ecm_profile_apply` (the per-group channel-profile outcome) and `journalRowsUnwritten`; nothing else in Dispatcharr's reply is passed through.

**A new Xtream Codes server URL needs the password in the same request** (bead `enhancedchannelmanager-ekmum`, the rule `POST /api/settings` applies since bead ivxuv). Dispatcharr keeps the stored account password when a `PUT` or `PATCH` leaves it out, and sends an `XC` account's password to its `server_url` on every refresh. ECM reads the account from Dispatcharr first; when the account is `XC` after the write, a password is stored, and the body moves `server_url` (or the legacy `url`) or changes `account_type` to `XC`, the body must carry a non-empty `password`. Otherwise the answer is **400** (`"The account password is required when changing its server URL: send password with the new server_url"`, or `"... when changing the account to Xtream Codes: send password with account_type XC"`) and nothing is sent to Dispatcharr. The URL is compared as a sync target `base_url` is: a different scheme, host, port, userinfo, path or query is a move; trailing slashes and the letter case of the scheme and host are not. A username-only change, a toggle, a `STD` account (its playlist URL is fetched as typed, with no username or password) and an account with no stored password need none.

**No read returns an account's password** (bead `enhancedchannelmanager-nqob0`). `GET /api/m3u/accounts/{id}`, `GET /api/providers` and the account create, `PUT` and `PATCH` responses leave `password` out and carry `password_configured` (`true` when a password is stored; the `***REDACTED***` placeholder a standard backup restores counts as not stored). The profile routes (`GET`, `POST` and `PATCH` under `/api/m3u/accounts/{id}/profiles/`, and the `profiles` inside an account) drop the credential keys (`password` and the like) from `custom_properties.user_info`, the provider's login reply Dispatcharr caches. `last_message` has URL credentials scrubbed. A caller that is not a human admin (a signed-in non-admin, or the MCP service key) also gets `server_url` cut to `scheme://host[:port]`, `username: null`, no `user_info.username`, and `search_pattern`/`replace_pattern` as `null`; a human admin, or an install with auth off, gets them as stored, except `server_url` (below). On a write, a `password` that is empty or `null` is not forwarded, so Dispatcharr keeps the stored one, as when the key is left out. A `password` that is a placeholder ECM shows (`***REDACTED***`, or `***` and up to 4 characters) answers **400** and nothing is sent to Dispatcharr.

**No read shows the credentials in an account's server URL** (bead `enhancedchannelmanager-5ke10`). A human admin, or an install with auth off, gets `server_url` with userinfo, credential-named query values (`username`, `password`, `token` and the like, plus the short `u`/`p` pair) and an Xtream Codes path pair masked; the scheme, host, port, the rest of the path and the other query values stay. `server_url_redacted` is `true` when the URL shown differs from the stored one (for any caller). On `PUT` and `PATCH`, a `server_url` that is exactly the URL shown keeps the stored one, so an edit form can send it back unchanged; it is then not a move for the Xtream Codes password rule above. A `server_url` that still holds `***REDACTED***` but is neither the stored URL nor the URL shown answers **400** on create, `PUT` and `PATCH`, and nothing is sent to Dispatcharr.

## M3U Digest

| Endpoint | Description |
|-|-|
| `GET /api/m3u/changes` | Get M3U change history (paginated, filterable) |
| `GET /api/m3u/changes/summary` | Get change summary for a time period |
| `GET /api/m3u/changes/groups` | Paginated recorded group identities plus saved exclusions; `m3u_account_id`, literal `search`, `page`, `page_size` (max 200) |
| `GET /api/m3u/changes/exclusions` | Read shared exact account/name view exclusions |
| `PATCH /api/m3u/changes/exclusions` | Apply atomic `add`/`remove` identity deltas, or `clear: true` alone; admin required when auth is enabled; MCP permitted |
| `GET /api/m3u/digest/settings` | Get digest email settings |
| `PUT /api/m3u/digest/settings` | Update digest email settings. `send_to_discord` and `send_to_webhook` (default `false`) send the digest to every enabled Discord / generic webhook alert method that takes Info alerts in the M3U refreshes category; a webhook receives one `ecm.alert.v1` document of category `m3u_digest` (`docs/user_guide/notifications/generic-webhook.md`). `include_group_patterns` / `include_stream_patterns` (lists of case-insensitive regex, default `[]`; GH #1069) scope every copy of the digest: when either is non-empty, a change is reported only if its group matches a group include pattern (whole change) or some of its stream names match a stream include pattern (only those names kept); `exclude_group_patterns` / `exclude_stream_patterns` then still apply and win. Each pattern is validated like the exclude patterns (at most 500 characters, must compile); an invalid one returns 400 and nothing is saved. Each of the four lists drops blank entries and exact duplicates (first kept) and holds at most 100 patterns (more returns 400). An omitted field is left unchanged and `[]` clears it. Admin-only when auth is enabled (bead f88y3.10); the MCP service principal passes, but in every auth mode it gets `403` naming the fields when it tries to change a delivery setting (`enabled`, `frequency`, `email_recipients`, `send_to_discord`, `send_to_webhook`), and nothing in that request is saved. Sending one with its stored value is not a change. MCP may still change the content settings (bead `enhancedchannelmanager-0wttx`; see `docs/auth_middleware.md`). |
| `POST /api/m3u/digest/test` | Send a test digest email, over the stored SMTP credentials, Discord destinations and webhook destinations. Admin-only when auth is enabled; the MCP service key is refused (bead 9kwzp.6). |

Changes list/summary responses omit saved view exclusions by default; pass
`include_excluded=true` to either endpoint for unfiltered retained history.
Account-history and digest callers remain unfiltered. Exclusions use
`{"m3u_account_id": 1, "group_name": "Sports"}` identities (positive integer,
exact name of 1–255 characters), not regex patterns. GET/PATCH exclusions
return `{"exclusions": [...]}`. PATCH accepts at most 1000 `add` and 1000
`remove` identities; overlap or combining either with `clear: true` returns
422 without changing the list. Independent deltas preserve unrelated saves.
The list is instance-wide and affects the tab only, not collection, retention
or digest notifications.

**Auth-disabled instances (bead `enhancedchannelmanager-2u4e0`):** `POST /api/m3u/digest/test` is one of twelve connection-test routes that also require an authenticated human admin while `require_auth` is false, on any instance that already holds an operator identity. Only an instance that never created a user reaches them anonymously. See `docs/auth_middleware.md` → "What `require_auth: false` permits".

## EPG

| Endpoint | Description |
|-|-|
| `GET /api/epg/sources` | List EPG sources, in every state: a source Dispatcharr has not downloaded yet (or whose download failed) is listed with `epg_data_count` 0 and its `status`. When Dispatcharr cannot be reached the answer is `502` `"Could not reach Dispatcharr to list EPG sources."`; a Dispatcharr error is `502` naming its status, and a Dispatcharr refusal is mapped as for the other EPG routes, never a bare `500` (bead `enhancedchannelmanager-cbhb7`) |
| `GET /api/epg/sources/{id}` | Get EPG source details |
| `POST /api/epg/sources` | Create EPG source (including dummy sources) |
| `PATCH /api/epg/sources/{id}` | Update EPG source |
| `DELETE /api/epg/sources/{id}` | Delete EPG source |
| `POST /api/epg/sources/{id}/refresh` | Refresh EPG source |
| `GET /api/epg/sources/{id}/sd-lineups` | List a Schedules Direct source's active lineups |
| `POST /api/epg/sources/{id}/sd-lineups` | Add a Schedules Direct lineup (`{"lineup": "..."}`) |
| `DELETE /api/epg/sources/{id}/sd-lineups` | Remove a Schedules Direct lineup (`{"lineup": "..."}`) |
| `POST /api/epg/sources/{id}/sd-lineups/search` | Search SD lineups by location (`{"country", "postalcode"}`) |
| `GET /api/epg/programs/{id}/poster` | Proxy a Schedules Direct program poster image |
| `POST /api/epg/import` | Trigger EPG import |
| `GET /api/epg/data` | Search EPG data (paginated) |
| `GET /api/epg/data/{id}` | Get individual EPG data entry. Allow-listed for the MCP key: `get_epg_grid` reads an entry's `tvg_id` to name a channel whose own `tvg_id` differs from its linked entry's, since guide rows carry only `tvg_id` (bead `enhancedchannelmanager-13dj6`) |
| `GET /api/epg/grid` | Programmes overlapping a time window, a bare JSON list. No parameters: the last hour and the next 24 hours (unchanged). `start` / `end` (ISO 8601; a value without an offset is UTC; an omitted `end` is `start` + 24 h) choose another window, bounded to the Guide's range: start at most 3 days before now, end at most 7 days after now, span at most 31 hours; outside that, or malformed, gets `400` naming the bound. `channel_profile_id` (integer ≥ 1) keeps only channels enabled in that profile. A window or profile needs Dispatcharr 0.31.0 or later: on an older one, or when ECM cannot read the Dispatcharr version, the answer is `409` with the reason, never the default window passed off as the one asked for (bead `enhancedchannelmanager-g5leo`). Allow-listed for the MCP key; the `get_epg_grid` tool sends all three |
| `GET /api/epg/grid/window-support` | `{"supported", "reason", "dispatcharr_version", "min_dispatcharr_version", "max_past_hours", "max_future_hours", "max_span_hours"}`: whether the connected Dispatcharr accepts a guide window (the version read is cached for 5 minutes; a failed read is not cached). The Guide disables its date picker with `reason` when `supported` is false. Not on the MCP allow-list |
| `POST /api/epg/match` | Match channels to EPG rows (`{"channel_ids", "epg_source_ids"}`); returns `exact` / `multiple` / `none` buckets, a `summary`, and `shared_epg_links` (selected channels already sharing one `epg_data_id`). Each match carries `match_source`: `"name"`, or `"stream_call_sign"` for a lead seeded only by a call sign on the channel's streams. A channel whose best match is such a lead has `requires_review: true` and is always in `multiple`, never `exact`, even as the only candidate; clients must not auto-assign it. Responses are cached for 5 minutes; the cache is dropped on EPG source changes and on any channel write ECM makes that sets `epg_data_id` or deletes a channel. Writes made outside ECM (Dispatcharr's own UI or API) are not seen, so a match can show the old links for up to 5 minutes after one |
| `GET /api/epg/lcn` | Get LCN (Logical Channel Number) for a TVG-ID |
| `POST /api/epg/lcn/batch` | Batch LCN lookup for multiple TVG-IDs |
| `POST /api/epg/migration/preview` | Build a signed, non-mutating XMLTV/Schedules Direct migration preview |
| `POST /api/epg/migration/apply` | Accept a signed preview for asynchronous application (`202`) |
| `GET /api/epg/migration/apply/{batch_id}` | Poll migration progress and per-channel outcomes |

### Guide migration

`POST /api/epg/migration/preview` accepts
`{"target_epg_source_id": 20}` and returns every channel classification, status
counts, and a five-minute signed `preview_token`. Only `ready` rows may be sent
to apply. A row is ready only when its LCN/station identifier resolves to
exactly one target EPG row.

`POST /api/epg/migration/apply` accepts the target source, preview token, and
the exact ready-row identities returned by preview. A valid request returns
`202 Accepted`:

```json
{
  "batch_id": "0123456789abcdef0123456789abcdef",
  "status": "running",
  "total": 2,
  "poll_url": "/api/epg/migration/apply/0123456789abcdef0123456789abcdef"
}
```

`batch_id` is 128 random bits rendered as 32 lowercase hexadecimal characters.
Poll the supplied URL until `status` is `completed` or `failed`. Running and
terminal responses include `processed`, `total`, and a `result` envelope with
the current counters (`mutated`, `updated`, `audit_failed`, `skipped`,
`failed`) plus all per-channel results produced so far. Result statuses are
`updated`, `updated_audit_failed`, `ambiguous_target`, `unsupported_origin`,
`semantic_drift`, `changed_since_preview`, or `failed`.

The ECM dialog polls until a terminal response while it remains open; it does
not impose a client-side wall-clock cutoff. Closing the dialog aborts client
polling but does not cancel the accepted server job. Transient network and
server errors retain the known batch ID and last partial result and are
retried. A not-found poll can indicate a server restart; the dialog preserves
the batch ID and directs the operator to build a fresh preview and reconcile
the affected channels in Dispatcharr.

Only one migration apply may run at a time; another POST receives
`409 Conflict`. Invalid, expired, reordered, or tampered preview identities
also receive `409` and must be previewed again. Job polling state is
process-local, is never pruned while running, and is retained for 30 minutes
measured from terminal completion. Status reads also perform expiry cleanup.
Poll access is bound to the immutable provider-kind and numeric/synthetic ID of
the administrator who accepted the job (renaming a user does not break polling;
the static MCP principal has its stable synthetic ID; auth-disabled mode
intentionally treats operators as equivalent). Authorization is checked at
acceptance and polling, not continuously during execution. Batch IDs must be
exactly 32 lowercase hexadecimal characters. Malformed, expired, unknown, and
foreign-owned IDs all return the same not-found response.

The process-local envelope and active-job marker are lost on restart.
Dispatcharr PATCH and ECM Journal commit are separate operations: cancellation,
restart, an indeterminate HTTP response, or failure between PATCH and Journal
can leave a changed channel without a corresponding Journal row. After any
interruption, do not infer upstream state from the missing job or Journal
alone. Build a fresh preview, verify affected channels directly in Dispatcharr,
and reconcile before retrying. Fatal polls intentionally contain only the
fixed `Guide migration failed.` message; detailed exceptions remain server-side.

Before any mutation, apply rebuilds one bounded source/target snapshot and
requires every signed target to remain the exact sole candidate. It then
refetches each current/target EPG row and channel immediately before PATCH.
Dispatcharr exposes neither a source-mapping revision nor compare-and-swap for
the channel update, so it cannot eliminate a non-migration writer changing
mapping state after the snapshot or the channel between the final GET and
PATCH. This accepted TOCTOU limitation is fail-closed wherever Dispatcharr
provides a revalidation point; rerun Preview after any skipped or uncertain
result.

## Channel Profiles

| Endpoint | Description |
|-|-|
| `GET /api/channel-profiles` | List all channel profiles |
| `POST /api/channel-profiles` | Create channel profile, with every channel enabled or with none (`start_empty`, below) |
| `GET /api/channel-profiles/create-options` | Whether a new profile may start empty on the connected Dispatcharr. Read-only |
| `GET /api/channel-profiles/{id}` | Get channel profile |
| `PATCH /api/channel-profiles/{id}` | Update channel profile |
| `DELETE /api/channel-profiles/{id}` | Delete channel profile |
| `PATCH /api/channel-profiles/{id}/channels/bulk-update` | Bulk enable/disable channels for a profile |
| `PATCH /api/channel-profiles/{id}/channels/{cid}` | Enable/disable a single channel for a profile |

**Starting a profile empty** (bead `enhancedchannelmanager-2qhk4`, Dispatcharr 0.30+). `POST /api/channel-profiles` takes `name` (string, required) and an optional boolean `start_empty`. Omitted, `null` or `false` creates the profile as before: Dispatcharr enables every existing channel in it. `true` creates it with no channels enabled, read back from Dispatcharr as `channels: []`. Dispatcharr before 0.30 ignores `start_empty` and would enable every channel anyway, so ECM answers `true` there with **409** and a `detail` naming the version it needs and the version it found, and sends nothing; it does the same when it cannot read the Dispatcharr version. A non-boolean `start_empty` (for example the string `"true"`) is a **422**. Other body fields still reach Dispatcharr for a human caller. The MCP service key may send only `name` and `start_empty`; any other field is refused with **403** naming it, before anything reaches Dispatcharr, in every auth posture.

`GET /api/channel-profiles/create-options` returns `{"start_empty": {"supported", "reason", "dispatcharr_version", "min_dispatcharr_version"}}`. `supported` is `false`, with a sentence in `reason`, when Dispatcharr is older than 0.30 or its version could not be read; the Channel Profiles dialog then shows the "No channels" choice disabled with that reason.

## Stream Profiles

| Endpoint | Description |
|-|-|
| `GET /api/stream-profiles` | List available stream profiles |
| `GET /api/stream-profiles/locked-report` | Name the locked stream profiles that are not Dispatcharr built-ins (earlier ECM restores could create them, and Dispatcharr refuses to delete them). Read-only. Returns `profiles` (`id`, `name`, `reason`: `not_built_in` or `duplicate_built_in_name`), `basis`, `guide` and `message` (`null` when there are none) |

## Providers

| Endpoint | Description |
|-|-|
| `GET /api/providers` | List M3U accounts (legacy) |
| `GET /api/providers/group-settings` | Get provider group settings |

## Settings

| Endpoint | Description |
|-|-|
| `GET /api/settings` | Get current settings. Secrets are never returned: API keys, tokens and passwords are reduced to `*_configured` booleans for every caller. Discord and Telegram destinations are [Alert Methods](#alert-methods) since GH #1026, so `discord_webhook_url`, `telegram_bot_token` and `telegram_chat_id` are no longer returned; `discord_configured` / `telegram_configured` remain and report whether an enabled Discord / Telegram alert method exists, and `webhook_configured` reports the same for generic webhook methods (it gates the M3U Digest page's webhook option). Includes the admin-only persistent-log policy fields `backend_log_file_max_bytes` (1-100 MiB) and `backend_log_file_backup_count` (1-9), and the Database Cleanup age windows `m3u_snapshot_days` (default 30), `m3u_change_log_days` (default 90) and `unique_client_connection_days` (default 90), in days. |
| `POST /api/settings` | Update settings. Only the fields a request sends are applied: every field may be omitted, `url` included, and an omitted field keeps its stored value, so a client can send just what it means to change. An explicit `null` on a field that has a value (`theme`, `url`, `smtp_port`, ...) is a 422; on a secret or a field documented as keep-on-omit it keeps the stored value. Secrets sent empty are also unchanged. Changing `url` needs the credential sent with it, as before in password mode (`password`) and now also in API key mode (`dispatcharr_api_key`; 400 otherwise, and nothing is saved); resending the stored `url` unchanged needs neither. The same rule covers every other stored secret and the host it is sent to (bead ivxuv): changing `smtp_host` needs `smtp_password`, `emby_base_url` needs `emby_api_key`, `plex_base_url` needs `plex_token` and `jellyfin_base_url` needs `jellyfin_api_key`, each non-empty in the same request, whenever a secret is stored. Otherwise the request is a 400 naming each field to send (`"<Secret> is required when changing the <destination>: send <secret> with the new <destination>"`, joined with `; `), and nothing is saved. Resending the stored value, clearing the destination to `""`, or changing it when no secret is stored needs none; a base URL that normalizes to the stored one is not a change. Turning SMTP encryption off is also a change for `smtp_password` (bead sx6mj): when the stored `smtp_use_tls` or `smtp_use_ssl` is true and the request leaves both false, with a non-empty `smtp_host` unchanged and a password stored, the request must send `smtp_password` or it is a 400 (`"SMTP password is required when changing the SMTP security to None: send smtp_password with smtp_use_tls and smtp_use_ssl both false"`). Switching between STARTTLS and SSL, or turning encryption on, needs none. A new `smtp_port` is a change too (same bead, PO decision: another port on the same host can be another service): with the host unchanged and a password stored, it needs `smtp_password` or is a 400 (`"SMTP password is required when changing the SMTP port: send smtp_password with the new smtp_port"`); an omitted port keeps the stored one. A request that changes the host, the port and the security mode asks for the password in one line. `smtp_password_configured` on `GET /api/settings` says whether an SMTP password is stored. Within `normalization_settings`, an omitted `disabledBuiltinTags` or `customTags` keeps its stored value; lists and maps such as `m3u_account_priorities` are replaced whole when sent. Every field is admin-only for writes when authentication is enabled (bead 69z37: the settings are one install-wide blob, so no field is a per-user preference, `theme` and `date_format` included): a non-admin, or the MCP service key, whose request changes any field gets `403` naming each refused setting by its Settings UI label, in request-field order (`"Only an administrator can change these settings: Theme, Date format. Nothing was saved. Ask an ECM administrator to make the change."`), and nothing is saved. A request that changes nothing (an unedited read-then-post) is accepted; a secret counts as a change whenever it is sent non-empty. `discord_webhook_url`, `telegram_bot_token` and `telegram_chat_id` are ignored if a client still sends them; create or edit a Discord / Telegram alert method instead. `public_base_url` is admin-only, validated as a bare `scheme://host[:port]` origin (400 otherwise) and normalized before storage; omitting the field keeps the stored value, an explicit empty string clears it. `user_timezone` (IANA name, empty for UTC) is admin-only because it sets the day rule active windows use (bead oo2mx); a changed non-empty value must be a name Python's `zoneinfo.available_timezones()` lists, other than `localtime` and `Factory` (names are case-sensitive; the `posix/` and `right/` trees are not listed), so browsers accept it too (bead hmdmc); anything else returns 400 and nothing is saved. Every restore path (DBAS restore, Full Backup ZIP, YAML import) applies the same rule and restores a refused name as empty (UTC), with a restore note. A refused name already stored is read as UTC. `m3u_snapshot_days`, `m3u_change_log_days` and `unique_client_connection_days` are admin-only whole numbers from 1 to 3650 (422 otherwise); omitting one, or sending `null`, keeps the stored value. The Database Cleanup task applies them on its next run. Persistent-log policy changes are saved immediately but applied after process restart; `restart_required` remains `true` on later saves while saved values differ from the live handler. |
| `POST /api/settings/test` | Test Dispatcharr connection. Admin-only when auth is enabled; the MCP service key is refused (bead i4qrp). A successful test can carry non-blocking notices beside `success: true`: `warning` (untested Dispatcharr version), `live_status_warning` (live status page blocked) and `user_level_warning` (bead lkckr: the Dispatcharr user is below admin, read from `GET /api/accounts/users/me/`; it names the user and what Dispatcharr leaves out for the reported version). None of them fails the test or blocks a save. |
| `POST /api/settings/test-smtp` | Test SMTP connection. Same gate as `/test`. An empty `smtp_password` uses the stored password only when `smtp_host` equals the stored host; for any other host it returns `success: false` asking for the password, and nothing is sent (bead ivxuv). It also returns `success: false` without connecting when the request turns off encryption the stored settings have (`smtp_use_tls` and `smtp_use_ssl` both false while either is stored true), unless the request sends `smtp_password` (bead sx6mj), and likewise for an `smtp_port` other than the stored one. Since 0.18.2-0277 the host is held to the outbound address policy before any connection (bead nnqqz): a refused or unresolvable host returns `success: false` with fixed text that names no host or address, and an allowed one is connected at the checked address with the host name kept for TLS. `POST /api/settings` refuses a changed `smtp_host` the policy refuses with a 400 (a name that does not resolve is still saved), a settings restore keeps the live SMTP host and password with a note, and every email send checks the host again. |
| `POST /api/settings/test-discord` | Test a Discord webhook URL supplied in the body (`webhook_url`) before it is saved; the Alert Methods dialog uses it for typed credentials. Same gate as `/test`. |
| `POST /api/settings/test-telegram` | Test a Telegram bot token and chat id supplied in the body (`bot_token`, `chat_id`) before they are saved. Same gate as `/test`. |
| `POST /api/settings/emby/test-connection` | Test an Emby server with operator-supplied credentials. Same gate as `/test` (bead 9kwzp.7). |
| `POST /api/settings/plex/test-connection` | Test a Plex server with operator-supplied credentials. Same gate as `/test`. |
| `POST /api/settings/jellyfin/test-connection` | Test a Jellyfin server with operator-supplied credentials. Same gate as `/test`. |
| `POST /api/settings/restart-services` | Restart background services. Admin-only when auth is enabled; the MCP service key is still admitted, because this rebuilds the tracker/prober from already-saved settings and reaches no caller-named host (bead 9kwzp.6). |
| `POST /api/settings/reset-stats` | Reset all statistics. Admin-only when auth is enabled; the MCP service key is refused, because the wipe is irreversible and has no rollback (bead 9kwzp.12). |
| `POST /api/settings/mcp-api-key` | Generate (rotate) the MCP API key and return it once as `mcp_api_key`. Human admin only: the MCP service key is refused. No confirmation field. |
| `DELETE /api/settings/mcp-api-key` | Revoke the MCP API key. Human admin only: the MCP service key is refused. The JSON body must be `{"confirm": "REVOKE MCP KEY"}`, matched exactly; a missing body or any other value returns `400` with `detail.code: "confirmation_required"` and the key is left untouched (bead 04c0u.12.1). |

Media connection tests retain HTTP 200 with `{"ok": true}` on success or
`{"ok": false, "error": "..."}` on connection failure. Error messages use stable
authentication, timeout, TLS, unreachable-host, malformed-response, or upstream-status
categories. Unknown exceptions return `Connection test failed. Check server logs for details.`
Raw network diagnostics and exception classes are not returned; detailed diagnostics
are sanitized in server logs (bead `enhancedchannelmanager-m8dvz`).

### Smart Sort settings

`GET /api/settings` and `POST /api/settings` use these fields for Smart Sort:

| Field | Type | Contract |
| --- | --- | --- |
| `stream_sort_strategy` | `"priority" \| "points"` | Selects the evaluator used by `mode: "smart"`. The default for settings files that predate this field is `"priority"`. |
| `stream_sort_priority` | `string[]` | Priority-mode criterion order. The implemented criterion names are `resolution`, `bitrate`, `framerate`, `video_codec`, `m3u_priority`, `audio_channels`, `custom_streams`, and `catchup`; `stream_sort_enabled` decides which entries participate. |
| `stream_sort_point_rules` | object[] | Ordered storage for Points rules. Storage order is returned unchanged for editing, but evaluation adds every matching rule, so order does not create precedence. The default is `[]`. |
| `stream_sort_tie_order` | `"current_order" \| "stream_id"` | How streams that tie on every chosen criterion are ordered, in both strategies and every Smart Sort caller (manual sort and `compute-sort`, including its direct modes; post-probe reorders; Channel Pipeline and Event Sync Smart Sort). `"current_order"` keeps their order in the channel (or in the submitted `stream_ids`); `"stream_id"` orders them by ascending stream ID. The default, also for settings files that predate this field, is `"current_order"`. |

Each `stream_sort_point_rules` entry has exactly four fields:

```json
{
  "criterion": "bitrate",
  "operator": "gte",
  "value": 6000,
  "points": 25
}
```

| Field | Validation and normalization |
| --- | --- |
| `criterion` | One of the eight Priority criteria above, or the Points-only health criteria `failed`, `black_screen`, `low_fps`, `low_bitrate`, `unstable`, and `stalled`. |
| `operator` | `eq`, `ne`, `gt`, `gte`, `lt`, or `lte` for numeric and `video_codec` rules. Boolean criteria (`custom_streams`, `catchup`, and the six health criteria) accept only `eq`. Symbol aliases such as `>=` are evaluator internals and are rejected by the settings API. |
| `value` | A finite JSON number for `resolution` (vertical pixels), `bitrate` (kbps), `framerate` (FPS), `m3u_priority` (unitless), and `audio_channels` (channel count); a case-insensitive supported codec name or alias for `video_codec`; or a JSON boolean for boolean criteria. Bitrate thresholds are converted from kbps to bps only when handed to the evaluator; persisted and returned values stay in kbps. Codec comparisons use the implemented rank `av1 > hevc/h265 > vp9 > h264/avc > vp8 > mpeg2video/mpeg2`, so aliases at one rank compare as equal. |
| `points` | Signed JSON integer. All matching values are summed; the highest total sorts first. |

Unknown or missing facts do not match a Points rule. For example, unknown
boolean metadata does not match even when the rule value is `false`. Equal
totals are ordered by `stream_sort_tie_order`. Points evaluation does not
apply Priority mode's failed/black-screen/low-FPS health buckets; model those
effects with explicit signed rules.

The API rejects an unknown strategy, criterion, operator, value type, codec,
non-finite number, non-integer `points`, or extra rule field with `422
Unprocessable Entity`. Explicit `null` for `stream_sort_strategy` or
`stream_sort_point_rules` also returns `422` with an instruction to omit the
field instead. A `stream_sort_tie_order` other than `"current_order"` or
`"stream_id"`, `null` included, returns `422`.

Omission is compatibility behavior, not a reset: if a cached or older client
omits `stream_sort_strategy`, the stored strategy is preserved; if it omits
`stream_sort_point_rules`, the stored rules are preserved; if it omits
`stream_sort_tie_order`, the stored tie order is preserved. An explicit empty
rule list clears the rules. Priority configuration and Points rules are stored
at the same time, so changing `stream_sort_strategy` does not erase the inactive
configuration.

See the [Channel Defaults guide](user_guide/settings/channel-defaults.md#choose-how-smart-sort-ranks-streams)
for operator-facing semantics and worked examples, and the [v0.18.2 release
evidence](validation/smart-sort-v0.18.2-readiness.md) for the automated consumer
matrix.

**Auth-disabled instances (bead `enhancedchannelmanager-2u4e0`):** the seven test routes above (`/test`, `/test-smtp`, `/test-discord`, `/test-telegram`, and the three `*/test-connection` routes) also require an authenticated human admin while `require_auth` is false, on any instance that already holds an operator identity. They reach the network with credentials the instance already stores and report the upstream verdict back. Only an instance that never created a user reaches them anonymously; `/restart-services` and `/reset-stats` are not affected. See `docs/auth_middleware.md` → "What `require_auth: false` permits".

## Event Sync Team Aliases

Operator team-alias dictionary for the Event Sync matcher's team-token layer (bead ti939.4.2): groups of known-equivalent team spellings (`Man Utd == Manchester United == MUFC`) that raise recall on abbreviation-heavy providers without lowering the fuzzy threshold. Stored as a JSON setting (no DB table); consulted on BOTH the team hard-reject and boost paths; strictly monotonic (an alias can never create a conflict). Aliases are corpus-gated by policy. See [`docs/event_sync.md`](event_sync.md) → "Team aliases (operator dictionary)".

| Endpoint | Description |
|-|-|
| `GET /api/event-sync/team-aliases` | Get the alias dictionary: `{groups: [{terms: [...], note}]}`. Empty by default. |
| `PUT /api/event-sync/team-aliases` | Full-replace write. Validates each term against the matcher's own team normalization (≥2 terms per group, no blank/identity-free terms, a term may appear in only one group; ≤200 groups, ≤50 terms/group, ≤100 chars/term). Journals before/after under category `event_sync`. Admin only when authentication is on (bead `enhancedchannelmanager-suwcv`): a non-admin gets `403` "Only an administrator can change the Event Sync team aliases." The MCP key is still admitted. |

## Stream Stats

| Endpoint | Description |
|-|-|
| `GET /api/stream-stats` | Get all stream probe statistics |
| `GET /api/stream-stats/summary` | Get probe statistics summary |
| `GET /api/stream-stats/{id}` | Get probe stats for a specific stream |
| `POST /api/stream-stats/by-ids` | Get probe stats for multiple streams |
| `POST /api/stream-stats/probe/{id}` | Probe a single stream and return its result. It reads that one stream from Dispatcharr (`GET /api/channels/streams/{id}/`) and answers inside the request budget (`ECM_REQUEST_TIMEOUT_SECONDS`, default 30 s; GH #1304, bead `enhancedchannelmanager-qllls`). Its limit is the probe timeout plus the bitrate sample (plus the resolution and black screen passes when they are on) plus 5 s, and never more than the budget less 3 s: 27 s with the defaults. A probe that runs past it is stopped and returns 200 with `probe_status` `"timeout"`, `timed_out` `true`, `timeout_seconds` and a fixed `error_message`; that result is not saved and the stream gets no strike, so the earlier result stands. It waits at most 5 s for a probe slot (the capacity wait setting is for background runs), then returns `probe_status` `"skipped"` with the named reason. 404 when Dispatcharr has no such stream, 502 when the stream cannot be read from Dispatcharr. The bulk probe is unchanged and has no such limit |
| `POST /api/stream-stats/probe/bulk` | Probe multiple streams |
| `POST /api/stream-stats/probe/all` | Probe all streams (background task). Admin-only when authentication is on (bead 5k016), like every probe control; see [Who may write](#who-may-write). The M3U refresh that `refresh_m3us_before_probe` runs first is skipped only when the request sends `skip_m3u_refresh: true` |
| `GET /api/stream-stats/probe/progress` | Get probe progress |
| `GET /api/stream-stats/probe/results` | Get results of last probe-all operation |
| `GET /api/stream-stats/probe/history` | Get probe run history |
| `POST /api/stream-stats/probe/cancel` | Cancel the running probe, Black Screen Scan or Playback Probe (both tasks own the prober while they run) |
| `POST /api/stream-stats/probe/reset` | Force reset stuck probe state. A running Black Screen Scan or Playback Probe stops; no new probe starts until it has |
| `POST /api/stream-stats/dismiss` | Dismiss probe failures for streams |
| `GET /api/stream-stats/dismissed` | Get list of dismissed stream IDs |
| `POST /api/stream-stats/clear` | Clear probe stats for specific streams |
| `POST /api/stream-stats/clear-all` | Clear all probe stats |
| `GET /api/stream-stats/struck-out` | List struck-out streams (exceeding failure threshold) |
| `POST /api/stream-stats/struck-out/remove` | Bulk remove struck-out streams from all channels |
| `GET /api/stream-stats/stale?days=7` | List stale streams: not probed by ECM in `days` days (or never), OR flagged `is_stale` by Dispatcharr's own M3U refresh, each tagged with which `reasons` fired |
| `POST /api/stream-stats/compute-sort` | Compute stream order without applying it. `mode: "smart"` uses the saved Smart Sort strategy; a criterion name requests a direct legacy one-field sort. |

### `POST /api/stream-stats/compute-sort`

Computes orders for one or more channels without writing to Dispatcharr. This
is the endpoint manual sorting uses with the browser's current, possibly staged,
stream lists.

**Request:**

```json
{
  "channels": [
    {"channel_id": 41, "stream_ids": [101, 202]}
  ],
  "mode": "smart"
}
```

`mode` defaults to `smart`. `smart` resolves the current
`stream_sort_strategy` and its saved Priority or Points configuration. Direct
modes are `resolution`, `bitrate`, `framerate`, `video_codec`, `m3u_priority`,
`audio_channels`, `custom_streams`, and `catchup`. A direct mode always uses the
legacy Priority evaluator for that one field and does not inherit a global
Points strategy. An unsupported mode returns `400 Bad Request`.

**Response: `200 OK`**

```json
{
  "results": [
    {
      "channel_id": 41,
      "sorted_stream_ids": [202, 101],
      "changed": true
    }
  ]
}
```

Results follow request channel order. `sorted_stream_ids` is the complete
computed order for that channel; `changed` compares it with the submitted
`stream_ids` sequence. Streams with equal Priority values (same health
category and criterion values) or equal Points totals are ordered by
`stream_sort_tie_order`: with `"current_order"` (the default) they keep their
relative order in the submitted `stream_ids`, so submit each channel's current
order (GH #1065); with `"stream_id"` they are ordered by ascending stream ID.
The output is a pure function of the settings, stream facts, and that
order. Streams without a `StreamStats` row are supported. If the request
contains no stream IDs, the response is `{ "results": [] }`.

The endpoint reads probe facts from ECM and fetches Dispatcharr metadata only
when the active criterion or Points rules require M3U Priority, Custom Streams,
or Catch-up. Missing metadata remains unknown and does not become `false` for a
Points rule. The response does not expose per-rule scores or explanations and
does not apply the returned order; consumers decide whether and how to stage or
write it.

## Enhanced Stats

| Endpoint | Description |
|-|-|
| `GET /api/stats/bandwidth` | Get bandwidth summary with in/out breakdown |
| `GET /api/stats/channels` | Get status of all active channels |
| `GET /api/stats/channels/{id}` | Get detailed stats for a channel |
| `GET /api/stats/activity` | Get system activity events |
| `POST /api/stats/channels/{id}/stop` | Stop a channel |
| `POST /api/stats/channels/{id}/stop-client` | Stop a specific client connection |
| `POST /api/stats/channels/{id}/next-stream` | Switch a playing channel to its next assigned stream (see below) |
| `POST /api/stats/channels/{id}/switch-stream` | Switch a playing channel to one of its assigned streams (see below) |
| `GET /api/stats/top-watched` | Get top watched channels |
| `GET /api/stats/unique-viewers` | Get unique viewer summary for period |
| `GET /api/stats/channel-bandwidth` | Get per-channel bandwidth stats |
| `GET /api/stats/unique-viewers-by-channel` | Get unique viewers per channel |
| `GET /api/stats/watch-history` | Get watch history log (paginated, filterable by channel/IP/days, includes user attribution) |

**Live stream control** (bead `enhancedchannelmanager-hg8sd`): `next-stream` and
`switch-stream` take the integer channel id (not the proxy UUID the stop routes
take) and drive Dispatcharr's `POST /proxy/ts/next_stream/{uuid}` and
`POST /proxy/ts/change_stream/{uuid}`. Both are admin-only and reachable by the
MCP key. `next-stream` takes no body. `switch-stream` takes `{"stream_id": <int>}`
and nothing else: `url` and every other field are refused with `422` naming them,
because Dispatcharr's `change_stream` plays any URL it is given. A `stream_id` not
assigned to the channel is refused with `422`; Dispatcharr itself would play it.
Neither route ever returns a stream URL.

ECM reads the channel's active stream back after the switch and answers:

| Status | `status` | Meaning |
|-|-|-|
| `200` | `confirmed` | The channel reads back as playing the target stream |
| `502` | `failed` | Dispatcharr's owning worker reported the switch failed, or Dispatcharr refused ECM's account (switching needs a Dispatcharr administrator) or rate-limited it |
| `504` | `unconfirmed` | Dispatcharr's owner never answered, the request timed out, or the read-back did not show the target |
| `409` | `failed` (body) or a string `detail` | The channel is not playing, has one stream (`next-stream`), is already on that stream, or Dispatcharr refused the switch (for example no M3U profile with a free connection) |

A `200` body, and the `detail` object of a `502`/`504`/upstream-refused `409`, is
`{"status", "channel_id", "stream_id", "previous_stream_id", "active_stream_id", "message"}`;
the other refusals carry a string `detail`. The switch is sent once and never retried. Every attempt that reaches
Dispatcharr is journaled under `channel` / `stream_switch`, with `mutation_source`
`mcp_ai` when the MCP key made it. The routes exist on every Dispatcharr version ECM
supports, so there is no version gate.

**Per-channel attribution fields**:

Each channel object, and each entry in `channel.clients[]`, carries
per-source attribution fields when an integration is enabled and the
session matches. Attribution is networking-agnostic (per-channel set
reconciliation, not an IP join); see
[Architecture § User Attribution Pipeline](architecture.md#user-attribution-pipeline)
for the model.

| Field | Type | Description |
|-------|------|-------------|
| `emby_viewers` | `[{user_id, user_name}] \| null` | Emby users on this channel/client. At channel level: the full distinct set. At client level: that connection's assigned user(s), either one for a 1:1 match, or the full set for a server-proxy connection carrying multiple viewers. Null if Emby disabled or no match. |
| `plex_viewers` | `[{user_id, user_name}] \| null` | Plex users on this channel/client (same shape as `emby_viewers`). `user_id` is `null` for Plex: `/status/sessions` exposes no stable id. Null if Plex disabled or no match. |
| `jellyfin_viewers` | `[{user_id, user_name}] \| null` | Jellyfin users on this channel/client (same shape as `emby_viewers`). Null if Jellyfin disabled or no match. |
| `emby_user_name` | `string \| null` | Singular display name. Usually the assigned (or most-recent, at channel level) Emby user's name. For a connection in a genuinely-ambiguous group it is instead the Option-B rollup label `"N viewers: a, b, …"` (and `emby_viewers` is left empty for that client so the UI renders the label verbatim rather than confident names). Provided for back-compat; prefer `emby_viewers`. |
| `plex_user_name` | `string \| null` | Singular Plex display name (same semantics as `emby_user_name`, including the Option-B rollup label). Prefer `plex_viewers`. |
| `jellyfin_user_name` | `string \| null` | Singular Jellyfin display name (same semantics, including the Option-B rollup label). Prefer `jellyfin_viewers`. |
| `attribution_source` | `'emby' \| 'plex' \| 'jellyfin' \| 'dispatcharr' \| null` | The source that wins display precedence (Emby > Plex > Jellyfin > Dispatcharr). |

Operator setup: see [`docs/user_guide/integrations/index.md`](user_guide/integrations/index.md).

## Popularity

| Endpoint | Description |
|-|-|
| `GET /api/stats/popularity/rankings` | Get channel popularity rankings (paginated) |
| `GET /api/stats/popularity/channel/{id}` | Get popularity score for specific channel |
| `GET /api/stats/popularity/trending` | Get trending channels (up or down) |
| `POST /api/stats/popularity/calculate` | Trigger popularity score calculation |

## Normalization

| Endpoint | Description |
|-|-|
| `GET /api/normalization/rules` | Get all rules organized by group |
| `GET /api/normalization/rules/{id}` | Get a specific rule |
| `POST /api/normalization/rules` | Create rule |
| `PATCH /api/normalization/rules/{id}` | Update rule |
| `DELETE /api/normalization/rules/{id}` | Delete rule |
| `GET /api/normalization/groups` | List rule groups |
| `POST /api/normalization/groups` | Create rule group |
| `GET /api/normalization/groups/{id}` | Get rule group |
| `PATCH /api/normalization/groups/{id}` | Update rule group |
| `DELETE /api/normalization/groups/{id}` | Delete rule group and all its rules |
| `POST /api/normalization/groups/reorder` | Reorder rule groups |
| `POST /api/normalization/groups/{id}/rules/reorder` | Reorder rules within a group |
| `POST /api/normalization/test` | Test a rule against sample text |
| `POST /api/normalization/test-batch` | Test all enabled rules against multiple texts |
| `POST /api/normalization/normalize` | Normalize text using all enabled rules |
| `POST /api/normalization/apply-to-channels` | Apply enabled rules to existing channels: admin-gated, rate-limited 5/minute, `dry_run=true` by default (see note below) |
| `GET /api/normalization/rule-stats` | Get stream match statistics per rule |
| `GET /api/normalization/lint-findings` | Read-only view of saved normalization rules that fail the current write-time linter (bd-eio04.7) |
| `GET /api/normalization/export` | Export normalization rules |
| `POST /api/normalization/import` | Import normalization rules |
| `GET /api/normalization/migration/status` | Get migration status |
| `POST /api/normalization/migration/run` | Run demo rules migration |

**Authorization (bead `enhancedchannelmanager-f88y3.8`):** every route above that writes (create, update, delete, both reorders, `/import`, `/migration/run`, and the mapping and apply-to-channels routes) requires an admin when authentication is enabled: an anonymous caller gets `401` and an authenticated non-admin gets `403` `Admin access required`. Reads, `/export`, and the compute-only POSTs (`/test`, `/test-batch`, `/normalize`, `/mappings/resolve`) stay open to any authenticated caller. The MCP service principal passes the gate; which routes it can reach is still decided by its capability matrix. With `require_auth` false nothing changes.

`POST /api/normalization/apply-to-channels` computes a diff of "what would change if we applied the current rule set to every existing channel" and, in execute mode, renames or merges per-row according to the caller-supplied `actions[]` array. Guarantees:

- **Admin-gated**: protected by `RequireAdminIfEnabled`; non-admin callers see HTTP 403 when auth is enabled.
- **Rate-limited**: 5 requests/minute per remote address (slowapi) to prevent runaway bulk-apply loops.
- **Dry-run by default**: `dry_run=true` returns `{dry_run, diffs, channels_with_changes}` without mutating. `dry_run=false` requires an explicit `actions[]` body; unspecified channels default to `skip`.
- **Single-flight execute**: only one concurrent execute run is allowed; a second caller sees HTTP 409.
- **Journaled**: every rename and merge writes a journal entry with the `rule_set_hash` captured at execute time for audit and undo.

See [`docs/normalization.md` §Re-normalize existing channels](normalization.md#re-normalize-existing-channels) for the operator workflow.

## Tags

| Endpoint | Description |
|-|-|
| `GET /api/tags/groups` | List all tag groups with counts |
| `POST /api/tags/groups` | Create tag group |
| `GET /api/tags/groups/{id}` | Get tag group with all tags |
| `PATCH /api/tags/groups/{id}` | Update tag group |
| `DELETE /api/tags/groups/{id}` | Delete tag group and all tags |
| `POST /api/tags/groups/{id}/tags` | Add tags to a group |
| `PATCH /api/tags/groups/{gid}/tags/{tid}` | Update a tag |
| `DELETE /api/tags/groups/{gid}/tags/{tid}` | Delete a tag |
| `POST /api/tags/test` | Test text against a tag group |
| `GET /api/tags/export` | Export all tag groups and tags |
| `POST /api/tags/import` | Import tag groups and tags |

**Authorization (bead `enhancedchannelmanager-f88y3.8`):** the create, update, delete and `/import` routes require an admin when authentication is enabled (`401` anonymous, `403` non-admin). The reads, `/export` and `POST /api/tags/test` stay open to any authenticated caller. The MCP service principal passes the gate, subject to its capability matrix. With `require_auth` false nothing changes.

## Stream Preview

| Endpoint | Description |
|-|-|
| `GET /api/stream-preview/{id}` | Preview a stream (proxy with optional transcoding) |
| `GET /api/channel-preview/{id}` | Preview a channel (proxy with optional transcoding) |

## Journal

| Endpoint | Description |
|-|-|
| `GET /api/journal` | Get journal entries (paginated, filterable) |
| `GET /api/journal/stats` | Get journal statistics |
| `DELETE /api/journal/purge` | Purge journal entries older than `days` (default 90, minimum 1). Entries a pending Channel Pipeline rollback retry needs (the run's `merge_stream`, `remove_stream` and `detach_stream` entries, while the run is marked `rollback_incomplete` or a rollback of it is in progress) are kept until the rollback completes (bead hjtln.35). Returns `{"deleted": n, "days": d}`, where `deleted` counts only the entries actually deleted. |

`GET /api/journal` accepts `page` (>= 1), `page_size` (1-250), `category`, `action_type`, `date_from`, `date_to`, `search`, `user_initiated`, and `batch_id`. Out-of-range `page`/`page_size` values return `422` rather than being silently clamped or passed through. Each result row carries `batch_id` in the response body: bulk operations (e.g. `POST /api/channel-pipeline/rules/bulk-update`, channel renumber) write **N per-entity rows sharing one `batch_id`** so callers can stitch a forensic view of a single batch. The `batch_id` query parameter (added in bd-s4sph) is an exact-match filter that hits `idx_journal_batch_id` directly. Pass the 8-character `batch_id` returned by a bulk handler to retrieve only that batch's rows. An unknown `batch_id` returns an empty result set (not `422`); the parameter is purely a filter. See the Channel Pipeline `bulk-update` notes above for a worked example.

Two `action_type` values under the `channel` category name outcomes that used to be indistinguishable from their successful counterparts, and both are worth filtering on: **`merge_unapplied`** for a pending merge the operator accepted that ECM could not apply to Dispatcharr (see [`POST /api/channel-merges/{id}/accept`](#post-apichannel-mergesidaccept)), and **`bulk_merge_incomplete`** for a bulk-merge group whose source channels are not all gone (see [`POST /api/channels/bulk-merge`](#post-apichannelsbulk-merge-sources_failed-and-the-incomplete-merge-action-type)). Both are in the ECM UI's Action dropdown, as **Merge Not Applied** and **Bulk Merge Incomplete**, and both are filterable through this endpoint.

## Notifications

| Endpoint | Description |
|-|-|
| `GET /api/notifications` | Get notifications (paginated, filterable by read status) |
| `POST /api/notifications` | Create a notification |
| `PATCH /api/notifications/{id}` | Update notification (mark as read) |
| `DELETE /api/notifications/{id}` | Delete notification |
| `PATCH /api/notifications/mark-all-read` | Mark all notifications as read |
| `DELETE /api/notifications` | Clear notifications (read only or all) |
| `DELETE /api/notifications/by-source` | Delete notifications by source |

## Alert Methods

| Endpoint | Description |
|-|-|
| `GET /api/alert-methods` | List all alert methods. Admin-only when auth is enabled; the MCP service key is **admitted**, so the shipped `list_alert_methods` tool keeps working. **The response `config` is MASKED**: `password`, `bot_token`, `webhook_url`, `api_key`, Telegram `chat_id`, and ntfy `topic` and `access_token` come back as `********` for every caller, so no protected value is disclosed. Other config keys are returned as stored, including ntfy `server_url` and Discord `username`. Until build 0096 this handler returned `config` verbatim (beads 9kwzp.10, 9kwzp.13). |
| `GET /api/alert-methods/types` | Get available alert method types. Admin-only when auth is enabled; the MCP service key is admitted, since the catalogue is static and holds no install data (bead 9kwzp.10). |
| `POST /api/alert-methods` | Create alert method. Admin-only when auth is enabled; the MCP service key is refused, because an alert method's `config` can carry credentials such as a webhook URL, bot token, SMTP password, or ntfy access token (bead 9kwzp.10). Creating an ntfy or generic webhook destination also requires a signed-in human admin on an owned instance when authentication is disabled; a genuine first-run instance with no operator identity retains anonymous setup access. |
| `GET /api/alert-methods/{id}` | Get alert method details. **The response `config` is MASKED** on the same terms as the list route. Admin-only when auth is enabled; the MCP service key is refused, because no MCP tool calls this route. Note the refusal withholds nothing, since `GET /api/alert-methods` returns the same masked fields for every method (beads 9kwzp.10, 9kwzp.13). |
| `PATCH /api/alert-methods/{id}` | Update alert method. Admin-only when auth is enabled; the MCP service key is refused, because an alert method's `config` can carry notification credentials (bead 9kwzp.10). Updating an ntfy or generic webhook destination has the same human-admin requirement on an owned auth-disabled instance as creating one. `config` replaces the stored config, except that a blank or masked Discord / Telegram / webhook secret keeps the stored value (a webhook header only for an unchanged URL; see below). |
| `DELETE /api/alert-methods/{id}` | Delete alert method. Admin-only when auth is enabled; the MCP service key is refused, because an alert method's `config` carries the webhook URL, bot token and SMTP password (bead 9kwzp.10). |
| `POST /api/alert-methods/{id}/test` | Send test notification, using the method's stored credentials. Admin-only when auth is enabled; the MCP service key is refused (bead 9kwzp.6). Also requires an authenticated human admin while `require_auth` is false, on any instance that already holds an operator identity (bead 2u4e0). |

An **alert method** is one configured destination (Discord webhook, Telegram bot, SMTP recipient list, or ntfy target) that ECM uses to notify operators about scheduled-task results, probe failures, M3U/EPG refresh outcomes, and other system events. Each method carries its own per-type `config` blob, four per-severity opt-in flags (`notify_info`, `notify_success`, `notify_warning`, `notify_error`), and an optional `alert_sources` filter that switches alert categories off or narrows them. **`method_type` uniqueness is NOT enforced**: multiple methods of one type can coexist, each with its own destination, severity opt-ins, and category filter.

Since GH #1026 every external destination is an alert method. There is no shared Discord webhook or Telegram bot under `/api/settings` any more: on startup, and after a settings restore, legacy `discord_webhook_url` / `telegram_bot_token` + `telegram_chat_id` values are moved into a `discord` method named `Discord` (config `username: "ECM Alerts"`) and a `telegram` method named `Telegram`, with all four `notify_*` flags on and `alert_sources` `null`, and the settings fields are cleared. An identical existing method is reused rather than duplicated; a non-allowlisted webhook or an incomplete or malformed Telegram pair is cleared without creating a method. Every alert is dispatched to the alert methods, filtered per method by severity and category, and batched into a 30-second digest per method.

`GET /api/alert-methods` returns an array of alert-method records. Each record carries:

```json
{
  "id": 7,
  "name": "Ops Email",
  "method_type": "smtp",
  "enabled": true,
  "config": { "to_emails": ["alice@example.com", "bob@example.com"] },
  "notify_info": false,
  "notify_success": true,
  "notify_warning": true,
  "notify_error": true,
  "alert_sources": null,
  "last_sent_at": "2026-04-25T14:30:12Z",
  "created_at": "2026-04-01T10:00:00Z",
  "updated_at": "2026-04-25T14:30:12Z"
}
```

`GET /api/alert-methods/{id}` returns one record of the same shape.

`config` shape varies by `method_type`, as **stored**:
- **`discord`**: `{ "webhook_url": "https://discord.com/api/webhooks/...", "username": "ECM Alerts" }`. Optional keys: `username` (the name posted under; omit to use the webhook's own name), `avatar_url`, and `include_timestamp` (default `true`).
- **`telegram`**: `{ "bot_token": "...", "chat_id": "..." }`. Optional keys: `parse_mode` (`HTML` default, `Markdown`, or `MarkdownV2`), `disable_notification` (default `false`), and `disable_web_page_preview` (default `true`).
- **`smtp`**: `{ "to_emails": ["alice@example.com", "bob@example.com"] }` (recipient list only; shared SMTP server settings live under `/api/settings`, see `smtp_*` fields)
- **`ntfy`**: `{ "server_url": "https://ntfy.sh", "topic": "ecm_alerts", "access_token": "..." }` (`access_token` is optional)
- **`webhook`** (generic JSON webhook, GH #1026 part 2): `{ "webhook_url": "https://hooks.example.com/ecm", "headers": { "Authorization": "Bearer ..." }, "timeout_seconds": 10 }`. `headers` (default `{}`, at most 10, values 1-1024 printable ASCII characters, no `Host` / `Content-Type` / `Content-Length` / `Transfer-Encoding` / `Connection` / hop-by-hop or proxy headers, https URL required when any is set) and `timeout_seconds` (integer 1-30, default 10; one deadline over the whole delivery, connect through response read) are optional; any other key is rejected. The URL must be absolute `http`/`https` without userinfo or a fragment and must pass the shared SSRF chokepoint (`security.ssrf.validate_outbound_url`, the `ssrf_outbound_mode` policy) on create, on update and, through the pinned transport, on every delivery; a hostname that resolves to a refused address is rejected with `400`. Deliveries POST the `ecm.alert.v1` JSON document documented in [Send Alerts to Any Tool with a Generic Webhook](user_guide/notifications/generic-webhook.md) (schema: `docs/schemas/ecm.alert.v1.json`), never follow redirects (a `3xx` is a failure), treat any `2xx` as delivered, and read at most 4 KB of the response.

**Reads mask protected values (bead 9kwzp.13).** Both read routes serialize through `AlertMethod.to_dict(include_sensitive=False)`, which replaces `password`, `bot_token`, `webhook_url`, `api_key`, and `access_token` with the literal `********` (or `null` when the stored value is empty). Two destination identifiers are masked on the same terms: ntfy `topic`, so an authenticated ntfy method reads back as `{ "server_url": "https://ntfy.sh", "topic": "********", "access_token": "********" }`, and Telegram `chat_id` (GH #1026), so a Telegram method reads back as `{ "bot_token": "********", "chat_id": "********" }`. A generic webhook's `webhook_url` and every `headers` VALUE are masked (header names are kept): `{ "webhook_url": "********", "headers": { "Authorization": "********" }, "timeout_seconds": 10 }`. There is **no** API path that returns the unmasked values. **Do not echo an ntfy read response back into a write**: the masked topic fails required-field validation, and a masked ntfy access token is explicitly rejected rather than persisted. For Discord and Telegram, `PATCH` treats a masked secret as "keep the stored value" (below); `POST` has nothing stored to keep, so a masked `webhook_url` or `bot_token` fails validation there.

`alert_sources` is either `null` / `{}` (send every category) or an object with an optional `"version": 1` and one section per category to filter. Every alert ECM raises carries exactly one category, and **a category with no section is enabled**. Every section accepts `enabled` (boolean, default `true`); three categories take an extra filter:

| Key | UI label | Covers | Extra section fields |
|-|-|-|-|
| `epg_refresh` | EPG refreshes | Per-source EPG refresh results, failures and timeouts | `filter_mode` (`all` \| `only_selected` \| `all_except`, default `all`) and `source_ids` (EPG source ids) |
| `m3u_refresh` | M3U refreshes | Per-account M3U refresh results, failures and timeouts | `filter_mode` and `account_ids` (M3U account ids) |
| `probe_failures` | Stream probes | Stream probe runs, including the scheduled `stream_probe` and `failed_stream_reprobe` tasks | `min_failures` (non-negative integer, default `1`). An alert reporting zero failures is always sent |
| `task_results` | Scheduled task results | Start and completion alerts from every other scheduled task | None |
| `channel_pipeline` | Channel pipeline | Auto-creation runs, caps, event sync warnings, and the `auto_creation` task's results | None |
| `dbas_backup` | DBAS backup and restore | Backup runs, cloud uploads, restores, and the `dbas_backup` / `dbas_restore` tasks' results | None |
| `dbas_sync` | Cross-instance sync | Skipped or failed cross-instance sync runs | None |
| `emby` | Emby | Emby logo clean-up progress and failures | None |
| `profile_conflicts` | Profile conflict review | Channel profile conflicts that need a decision | None |
| `other` | Other | Anything else, including alerts posted through `POST /api/notifications` and alerts raised without a category | None |

```json
{
  "version": 1,
  "emby": { "enabled": false },
  "epg_refresh": { "filter_mode": "only_selected", "source_ids": [5] },
  "probe_failures": { "min_failures": 3 }
}
```

An `only_selected` filter drops an alert of that category that carries no source or account id; `all_except` sends it. Validation returns `400` when a known category's section is not an object, `enabled` is not a boolean, `filter_mode` is not one of the three values, `source_ids` / `account_ids` is not an array, or `min_failures` is not a non-negative integer. On `POST`, `null` and `{}` are both stored as `null`. On `PATCH`, `{}` clears the filter, while `null` or an omitted field leaves the stored filter unchanged; any other value replaces the whole filter.

`POST /api/alert-methods` accepts:

```json
{
  "name": "Ops Email",
  "method_type": "smtp",
  "config": { "to_emails": ["alice@example.com", "bob@example.com"] },
  "enabled": true,
  "notify_info": false,
  "notify_success": true,
  "notify_warning": true,
  "notify_error": true,
  "alert_sources": null
}
```

`name`, `method_type`, and `config` are required; the four `notify_*` flags and `enabled` default per the table above; `alert_sources` defaults to `null` (send everything). The handler rejects unknown `method_type` values with `400`. Per-type `config` is run through that type's `validate_config()`: for SMTP, every entry in `to_emails` must pass an HTML5-style email regex and is rejected if it contains any of `\r \n < > :` (defense-in-depth against header injection at the SMTP sink, bd-6e8gv). The response is the abbreviated form `{ id, name, method_type, enabled }`; round-trip via `GET /api/alert-methods/{id}` for the full record.

For `method_type: "discord"`, `webhook_url` must be an `https` URL on `discord.com`, `discordapp.com`, `canary.discord.com` or `ptb.discord.com` whose path starts `/api/webhooks/`; anything else is rejected with `400` and `Invalid Discord webhook URL — must be an https webhook on discord.com / discordapp.com (e.g. https://discord.com/api/webhooks/...).` For `method_type: "telegram"`, `bot_token` must match `^\d+:[A-Za-z0-9_-]+$` (`400`, `Invalid bot token format`). The same checks run on `PATCH`, and the Discord and Telegram senders re-check before every send, so a row restored from an older backup with a non-conforming value is logged and skipped rather than sent.

For `method_type: "ntfy"`, `server_url` and `topic` are required. The server URL must be an absolute HTTP(S) URL with a host and valid port; embedded credentials, whitespace, backslashes, queries, and fragments are rejected. A path is allowed for self-hosted deployments. `topic` must match `^[-_A-Za-z0-9]{1,64}$`. If present, `access_token` must be a non-empty string without line breaks, must not be the API mask literal, and requires an HTTPS server URL. Tokenless HTTP remains supported for intentionally isolated self-hosted servers.

**SMTP `to_emails` shape (bd-9vz32):** the canonical write shape is `list[str]`. The route accepts either `list[str]` or a legacy comma-joined `str` on POST/PATCH and normalizes string input to a list **before** persistence, so reads from rows written after bd-9vz32 always return `list[str]`. This is a **write-strict / read-tolerant** contract: pre-bd-9vz32 rows that were stored as a `str` continue to load (the SMTP runtime path coerces both shapes via `_coerce_to_emails_to_list`), so no Alembic migration is needed for the JSON-blob field. Writers should send `list[str]`; readers should expect `list[str]` for any row created or last-updated after bd-9vz32 and tolerate `str` for older rows.

`PATCH /api/alert-methods/{id}` is a partial update: every field on the body is `Optional`, and only fields present on the wire are touched. The common shape since PR #163 is **config-only** (e.g. `{"config": {"to_emails": [...]}}`), used by the Settings → Email Alerts panel to push recipient changes without re-sending the unchanged severity flags. The handler validates the same per-type `validate_config()` and applies the same SMTP `to_emails` canonicalization on PATCH as on POST. Omit `config` to change only `name`, `enabled`, the `notify_*` flags, or `alert_sources`; that is how the Settings → Alert Methods edit dialog saves Email and ntfy rows. `404` if the method doesn't exist; `200` with `{"success": true}` on success.

**`config` is REPLACED, not merged.** The partial-update semantics are per top-level field: sending `config` overwrites the whole stored blob with what you sent, so any key you omit is dropped. Required fields omitted from the replacement are rejected with `400`, but an omitted optional ntfy `access_token` is removed.

**Exception for Discord and Telegram secrets (GH #1026).** In a replacement `config`, a Discord `webhook_url` or a Telegram `bot_token` / `chat_id` that is omitted, `null`, empty, or the mask `********` keeps the stored value. A client can therefore change a destination's other config keys (for example Discord `username`) by echoing the masked read response back, without ever holding the secret. Every other key is still replaced. The Settings edit dialog relies on this: it starts from the stored config and sends the mask for any secret box left blank.

**Generic webhook secrets.** A webhook `webhook_url` follows the Discord rule (omitted, `null`, empty or `********` keeps the stored URL). A `headers` value of `********` keeps the stored value of the header with the same name (case-insensitive) **only while the resulting `webhook_url` equals the stored one**; with a new URL the mask is left in place and validation rejects it with `400`, so a stored bearer token can never be re-aimed at a different host. A header omitted from the replacement `headers` object is removed.

ntfy deliberately does **not** get this rule. Keeping a stored access token across a config change would let the token follow a `server_url` change to a server it was never given for, so an ntfy config update must always carry the token again. To change an authenticated ntfy target, send the complete config with the real token; it cannot be recovered from a masked GET response. The Settings UI therefore creates ntfy methods and edits their name, enabled flag, severities and `alert_sources`, but never their config.

`DELETE /api/alert-methods/{id}` removes the row and unloads the method from the in-memory `AlertMethodManager`. `404` if the method doesn't exist; `200` with `{"success": true}` on success. Deletion is unconditional: alerts in flight at deletion time are not buffered or re-routed.

`POST /api/alert-methods/{id}/test` invokes the method's `test_connection()` and sends a real test message to its stored destination, including ntfy. Returns `{"success": <bool>, "message": <str>}` describing the outcome. `404` if the method doesn't exist; `200` with `success: false` if the method exists but the test failed. Failed tests are **not** modeled as `5xx`.

ntfy delivery posts the UTF-8 message body to `<server_url>/<topic>` with the alert title and priority headers, plus `Authorization: Bearer <access_token>` when configured. ECM treats only an upstream HTTP `200` as successful delivery; other statuses, redirects, timeouts, and connection failures return false without reading the upstream response body. Priority maps as follows: `info` and `success` → `3`, `warning` → `4`, and `error` → `5`. Alert-method deliveries use the existing 30-second digest buffer, so the priority of a combined ntfy message is the highest severity in that digest.

`GET /api/alert-methods/types` returns the registry of available method types with their required and optional config fields:

```json
[
  { "type": "discord", "display_name": "Discord Webhook", "required_fields": ["webhook_url"], "optional_fields": { "username": "ECM Alerts", "avatar_url": "", "include_timestamp": true } },
  { "type": "telegram", "display_name": "Telegram Bot", "required_fields": ["bot_token", "chat_id"], "optional_fields": { "parse_mode": "HTML", "disable_notification": false, "disable_web_page_preview": true } },
  { "type": "smtp", "display_name": "Email", "required_fields": ["to_emails"], "optional_fields": {} },
  { "type": "ntfy", "display_name": "ntfy", "required_fields": ["server_url", "topic"], "optional_fields": { "access_token": "" } },
  { "type": "webhook", "display_name": "Generic webhook (JSON)", "required_fields": ["webhook_url"], "optional_fields": { "headers": {}, "timeout_seconds": 10 } }
]
```

This endpoint is the discoverable registry contract for API clients. The current Settings UI does not generate forms from this response: Discord, Telegram and generic webhooks use the **Add alert destination** dialog, ntfy has a dedicated create form, and the `Email` SMTP method is created by the Email Alert Recipients field.

For scheduled-task results, every enabled method is considered after the task's `send_alerts` master gate and matching `alert_on_*` severity gate pass. `send_to_email`, `send_to_discord`, `send_to_telegram` and `send_to_webhook` each gate **every** method of that type (`send_to_webhook`: every generic webhook method; it defaults to `true`, also for tasks that predate it). There is no `send_to_ntfy` field on scheduled-task records or APIs: enabled ntfy methods receive eligible task alerts regardless of the `send_to_*` values. Each remaining method then applies its own `notify_*` flag and its `alert_sources` filter for the alert's category. Scheduled-task alerts are categorized by task: `stream_probe` and `failed_stream_reprobe` → `probe_failures`, `auto_creation` → `channel_pipeline`, `dbas_backup` and `dbas_restore` → `dbas_backup`, and every other task → `task_results`. TaskEngine is the single owner of scheduled `stream_probe` and `failed_stream_reprobe` completion alerts; the gates and the `probe_failures` filter apply once, and no method receives a duplicate. Manual and other non-scheduled probes retain their direct completion-alert path. Alerts that are not scheduled-task results (EPG and M3U refresh watchers, manual probes, Emby, profile conflict review, and others) have no task gates and go straight to each method's `notify_*` and `alert_sources` checks.

## Scheduled Tasks

| Endpoint | Description |
|-|-|
| `GET /api/tasks` | List all tasks with status |
| `GET /api/tasks/{id}` | Get task details with schedules |
| `PATCH /api/tasks/{id}` | Update task configuration. `dbas_restore` refuses a non-null `artifact_path` or `confirm_apply: true` with 422. |
| `POST /api/tasks/{id}/run` | Run task immediately. Database Cleanup and DBAS backup/restore/sync tasks require a human admin; the MCP service principal cannot activate them. `dbas_restore` refuses an `artifact_path` parameter with 422; start a restore through `POST /api/backup/restore-dbas` or `POST /api/backup/restore-dbas-saved`. |
| `POST /api/tasks/{id}/cancel` | Cancel running task |
| `GET /api/tasks/{id}/history` | Get task execution history |
| `GET /api/tasks/engine/status` | Get task engine status |
| `GET /api/tasks/history/all` | Get execution history for all tasks |
| `GET /api/tasks/{id}/parameter-schema` | Get parameter schema for a task type |
| `GET /api/tasks/parameter-schemas` | Get all task parameter schemas |
| `GET /api/tasks/{id}/schedules` | Get task schedules |
| `POST /api/tasks/{id}/schedules` | Add schedule to task. Database Cleanup and DBAS backup/restore/sync schedule writes require a human admin. |
| `PATCH /api/tasks/{id}/schedules/{sid}` | Update schedule |
| `DELETE /api/tasks/{id}/schedules/{sid}` | Delete schedule |

Each row from `GET /api/tasks/{id}/history` carries a `status` from a closed
set: `running`, `completed`, `completed_with_warnings`, `failed`, `cancelled`.
`completed_with_warnings` is a run that reached the end and left real, kept
state without being clean — some items failed, or the task reported itself
degraded (a DBAS restore that applied every row and left a channel with no
playable stream). **It is not a failure**, its `success` field is `true`, and
the run's notification for the same event is a `warning`. A consumer that
branches on `status` should treat it alongside `completed`; rows written before
build `0.18.1-0036` only ever carry `completed` or `failed`.

`GET /api/tasks/{id}/parameter-schema` returns two lists. `parameters` are
schedule-configurable — the schedule editor renders them and they are persisted
with the schedule. `run_parameters`, when present, are ad-hoc parameters the task
honours **only** inside the `parameters` object of `POST /api/tasks/{id}/run`,
and are never persisted to a schedule. `dbas_backup` declares its encryption
parameters (`passphrase`, `include_credentials`, `acknowledge_unrecoverable`)
this way: a passphrase applies to one manual run and there is nowhere safe to
keep it at rest for an unattended one. Sent at the top level of the run request
instead of inside `parameters`, they are ignored and a plain artifact is
produced.

For `auto_creation`, schedule `parameters` must contain a non-empty, unique
`rule_ids` array. Every rule must be enabled, inside its active date window
(inclusive calendar days in the Settings `user_timezone`, UTC when unset),
and valid when the schedule is created or enabled and again when it runs. A
stale scope fails without falling back to all rules. Schedule-list responses add
`selection_error` when a stored scope can no longer run; such a schedule may be
disabled or repaired but cannot be enabled unchanged. `POST /api/tasks/auto_creation/run`
with `schedule_id` uses the same exact scope even when that child schedule is
disabled, matching the existing run-now convention.

## Channel Pipeline

> **Deprecated alias:** every endpoint below is also reachable at the old `/api/auto-creation/...` prefix. The alias forwards to the same handler and continues to work, but is hidden from the OpenAPI schema and should not be used in new integrations. Use the canonical `/api/channel-pipeline/...` paths shown here.

| Endpoint | Description |
|-|-|
| `GET /api/channel-pipeline/rules` | List all rules sorted by priority |
| `GET /api/channel-pipeline/rules/{id}` | Get rule details |
| `POST /api/channel-pipeline/rules` | Create rule |
| `PUT /api/channel-pipeline/rules/{id}` | Update rule |
| `DELETE /api/channel-pipeline/rules/{id}` | Delete rule |
| `POST /api/channel-pipeline/rules/bulk-update` | Apply the same scalar field changes to multiple rules; rejects `conditions`/`actions` (see notes below) |
| `POST /api/channel-pipeline/rules/reorder` | Reorder rules by priority |
| `POST /api/channel-pipeline/rules/{id}/toggle` | Toggle rule enabled state |
| `POST /api/channel-pipeline/rules/{id}/duplicate` | Duplicate a rule |
| `POST /api/channel-pipeline/rules/{id}/run` | Run a single rule (supports dry_run). Like `/run`, `/run-selected` and the execute phase of `/run/commit`, it answers 409 while a rollback or snapshot restore is in flight, with a detail saying a rollback is in progress; nothing is started and no execution row is created (a commit's plan is not consumed, so it can be committed afterwards). A scheduled or post-M3U-refresh run in that window is skipped with a WARNING log instead: a scheduled run records a failed task result with error `ROLLBACK_IN_PROGRESS`; the post-refresh run leaves the refresh pending, and the next check runs it (bead hjtln.26) |
| `POST /api/channel-pipeline/run` | Run the full pipeline (execute or dry_run). Optional `preview_trigger: "m3u_refresh"` (dry run only; 422 otherwise) previews the M3U-refresh trigger's create-versus-defer decision; see note below |
| `POST /api/channel-pipeline/run-selected` | Run exactly the submitted `rule_ids` as one execution. The selection is validated atomically; empty, duplicate, unknown, disabled, inactive, or invalid rules reject the whole request. Accepts the same dry-run-only `preview_trigger` |
| `GET /api/channel-pipeline/executions` | Get execution history (paginated). Each execution carries `rollback_incomplete` and `rollback_not_reverted` (bead hjtln.19): see the next row. |
| `GET /api/channel-pipeline/executions/{id}` | Get execution details (optional log/entities). `rollback_incomplete` is true while the last rollback or snapshot restore of the run left a change a retry can still revert, so the run was not marked rolled back; its status stays what it was (`completed`, `completed_with_errors`, `capped`, `failed`, `abandoned` or `interrupted`; there is no separate status). `rollback_not_reverted` is then `{"streams_not_restored": [...], "entities_not_reverted": [...], "failed_channels": [...]}`, the lists that attempt's `/rollback` or `/restore-snapshot` response returned, in the same shapes (a list the path does not report is empty); it is `null` when `rollback_incomplete` is false. A retry that leaves changes replaces the lists with what is still left; a retry that finishes clears both and marks the run `rolled_back`. A leftover no retry can fix (`stream_deleted`, `channel_deleted`, `rejected`, `remove_rejected`) never sets the flag on the journal-driven paths. On the snapshot restore every `failed_channels` entry sets it, because each holds that path open; a snapshot channel Dispatcharr reports as not found (deleted since the run) is listed in `skipped_channels` instead and never sets or keeps it (bead hjtln.36), so a flagged run whose only leftover is such a channel is cleared, and its retained data released, by the next restore that finishes. Likewise a run-created channel or group the snapshot restore leaves in place because Dispatcharr refused its delete for good (a permanent 4xx, such as a group an M3U account links) is listed in `entities_not_reverted` and never sets or keeps the flag; while a `failed_channels` entry keeps it, the record lists that entity too (beads ew4p6 and 9bnrd). A refused rollback (still running, unreadable journal, no confirm) leaves the flag as it was. A retry of a no-snapshot run whose record lists a retryable stream leftover, after the cleanup task deleted the run's journal entries, is refused before any write with `success: false`, `journal_purged: true`, `rollback_incomplete: true` and an `error`; the flag and the list stay. On a snapshot run the confirmed retry of a surgical revert whose journal was deleted is not refused: the journal no longer covers the run, so it falls back to the full snapshot restore, which overwrites post-run changes and, if it succeeds, clears the flag. The `auto_creation_blob_days` cleanup does not null the saved entities of a flagged run, and the pre-run snapshot prune (`auto_creation_snapshot_days`, `auto_creation_snapshot_max`) neither deletes a flagged run's snapshot nor counts it toward the cap, until the flag is cleared. Both prunes also skip a run whose rollback or snapshot restore is in progress in the same process. The journal purges (`journal_days` in the Database Cleanup task, `DELETE /api/journal/purge`, and the 30-day purge at startup) keep a flagged run's `merge_stream`, `remove_stream` and `detach_stream` journal entries, the ones a retry reads, until the flag is cleared; its other journal entries age out as usual (bead hjtln.35). The Database Cleanup task and `DELETE /api/journal/purge` also keep them while a rollback or snapshot restore of the run is in progress in the same process; the startup purge does not. The API returns the lists in full; the UI and the MCP list show the first 20. |
| `GET /api/channel-pipeline/executions/{id}/rollback-preview` | Read-only preview of what `/rollback` would do to channel fields and, for a run that merged nothing, stream lists (beads hjtln.30, 96wbv and rmjpm). It covers every no-snapshot run, whether or not it merged streams. Admin only. Writes nothing to Dispatcharr or ECM and journals nothing. For a no-snapshot run, whether or not it merged streams (`field_restores_checked: true`; bead rmjpm) it reads each channel concerned once and returns `overwritten_field_changes` (fields whose current value, `replacedValue`, the rollback would replace with the pre-run `restoredValue`; a channel number is `field: "channel_number"`), `skipped_field_restores` (fields it cannot restore: `channel_deleted`, `no_previous_value`), `stream_list_changes` (for a run that merged nothing, as described under `/rollback`) and `number_collisions` (restored channel numbers another channel would then also use, as described under `/rollback`; `number_collisions_checked` is false when the channel list could not be read), in the shapes `/rollback` returns. The preview leaves out the channels the rollback would delete. For any other run (snapshot, nothing recorded, unreadable journal, still running, rolled back, dry run) `field_restores_checked` and `number_collisions_checked` are false and the lists are empty. 404 for an unknown execution. The rollback confirmation in the UI and the `preview_channel_pipeline_rollback` MCP tool read it. The state can change before the rollback runs, so `/rollback` lists them again. |
| `POST /api/channel-pipeline/executions/{id}/rollback` | Rollback an execution. With a pre-run snapshot it requires `confirm=true` (409 otherwise); once confirmed, an event_sync attach run whose journal fully covers its attaches is reverted SURGICALLY (only the run-added stream ids removed, post-run Dispatcharr churn preserved; response carries `surgical_unmerge: true`), otherwise it delegates to the full snapshot restore. The snapshot restore never writes channel numbers. Without a snapshot (the legacy path), a run that merged streams rolls back through the journal-driven unmerge, which removes the streams the run attached (from both journal shapes: the `stream_ids` lists of a direct run and the one-row-per-stream `stream_id` rows of a prepare/commit run); a run that merged nothing writes back the stream lists recorded on its modified channels, newest first, and only `streams` from each record (bead rmjpm). Either way it then puts the channel number, logo, tvg_id, EPG and stream-profile values the run wrote back to their pre-run values (beads hjtln.8, hjtln.30, 96wbv and rmjpm; PO decision 2026-12-05). A channel number is one more field, with `field: "channel_number"` in the lists below, compared with the routes' `numbers_match_baseline`, so `120` and `120.0` are one number. Those fields are restored even when somebody changed them after the run. Before beads 96wbv and rmjpm a number was restored only if a fresh read showed the channel still on the number the run finally left (bead wbqlf), and otherwise left as found and listed in `skipped_number_restores`. Each channel is read once before its first field write; a field whose value then is neither what the run wrote nor its pre-run value is still restored and listed in `overwritten_field_changes` (`channelId`, `channelName`, `field`, `replacedValue` (absent when the channel could not be read), `restoredValue`, `runValue` when recorded, `reason`: `changed_since_run`, `no_baseline` for a record saved before the run's written value was recorded, so the replaced value may be the run's own, or `unread` when the read failed and the write went ahead unchecked). Only fields the run wrote are restored, and never `logo_url`, which is not a Dispatcharr channel field (the channel serializer has none; a record that carries it, from an older build, is ignored for it). A write that carries several fields and fails is retried one field at a time, so a refused field does not leave the others behind. A field is skipped only when restoring it is impossible, and is then listed in `skipped_field_restores` (`channelId`, `channelName`, `field`, `previousValue` when recorded, `reason`: `channel_deleted`, `no_previous_value`, `rejected` with `statusCode`, where `previousValue` is the value refused, or `restore_failed`, which is also listed in `entities_not_reverted` and leaves the rollback retryable). A field the run wrote twice goes back through each step to its first pre-run value and is listed once; a refused intermediate value does not stop the earlier step, so the field still reaches its pre-run value and the refusal is dropped from both `skipped_field_restores` and `entities_not_reverted`; whether a later change is overwritten is decided once per field against the value the run finally left, not any value it passed through, so a later change back to one of the run's intermediate values is still listed, in the preview and the result alike; a retryable failure (or a deleted channel) stops that field's earlier steps, and each landed step is marked `restored_fields` on the run so a retry resumes. The legacy response always carries both lists (empty when nothing applies). A channel the run created is deleted and neither checked nor listed. `entities_restored` counts only restore writes that landed (the stream-list writes plus the field writes; a record holding both a stream list and fields counts once for each write). A number record saved before build 0121 has no recorded number: it is restored too, and a different current number is listed with `reason: "no_baseline"` (beads 96wbv and rmjpm; until then a merged run neither read nor wrote it and listed it with reason `not_restored_merge_rollback`, and a run that merged nothing wrote it unread). The response also carries `number_collisions`: one entry per restored channel number another channel then also uses (`channelId`, `channelName`, `number`, `otherChannelId`, `otherChannelName`). Dispatcharr allows two channels on one number (`channel_number` is a non-unique float), so the number is restored anyway and the collision is only reported. The channel list is read once, after the restores, and indexed by number, so the check is linear in the size of the lineup; channels this rollback renumbered count on their restored number, channels it actually deleted are not counted (a created channel whose delete failed still holds its number and is counted), and a channel with no number collides with nothing. `number_collisions_checked` is false when the list could not be read or a page of it carried no `count` (nothing is listed then; the rollback is not affected). A retried rollback checks only the numbers it restored in that attempt; a number an earlier attempt already put back is not checked again. For a run that merged nothing the response also carries `stream_list_changes`: the recorded stream list is the channel's whole list, so writing it back undoes any stream added or removed since. Each such channel is listed once, compared with the list the rollback ends on (the oldest record's), from the same single channel read the field restore uses: `channelId`, `channelName`, `removedStreams` (on the channel now, taken off), `restoredStreams` (put back), each `[{"id", "name" when the channel read gave one}]`, and `orderOnly` (true when only the order changes, which the rollback restores); `unread: true` instead when the channel could not be read and the list was replaced without checking. A channel none of whose writes landed is not listed (its failed write is in `entities_not_reverted`), nor a deleted one; when a newer write fails and an older one lands, the channel is listed against the list that landed, and the failed write is still in `entities_not_reverted`. A run that merged streams rolls back through the journal unmerge, which removes only the streams the run added, so its `stream_list_changes` is always empty. The journal row adds ", replaced N channel stream list(s) that had changed". The journal row adds ", restored N channel number(s) another channel also uses". The legacy response still carries `skipped_number_restores` for older callers; since beads 96wbv and rmjpm it is always empty. The journal-driven paths (the legacy path and the surgical event_sync revert) also put back, on each channel's live list, the streams the run removed (its `remove_stream` journal rows; bead hjtln.9), each in its original place relative to the streams still on the channel; a stream the run removed and later re-added, or added and later removed, nets to no change. A row journaled before the order was recorded puts its stream back at the end. A stream that cannot be put back is left out and listed in `streams_not_restored` (`channelId`, `channelName`, `streamId`, `reason`: `stream_deleted` when it no longer exists in Dispatcharr, `stream_lookup_failed` when existence could not be checked, `restore_failed` when the channel read or write failed, `remove_failed` for a stream the run ADDED that is still on the channel because the channel read or write failed; when the channel could not be read, every stream the run added to it is listed; `channel_deleted` when Dispatcharr answered the channel read or write with 404, listing the removed streams only, since the added ones went with the channel; `rejected` / `remove_rejected` for a removed / an added stream when Dispatcharr answered with any other permanent 4xx, with `statusCode`); both responses always carry it (empty when everything came back). Both also carry `entities_not_reverted` (`entityType`, `entityId`, `entityName`, `reason`: `delete_failed` for a channel or group the run created that could not be deleted, `restore_failed` for a modified channel whose earlier state could not be written back, `channel_deleted` when that channel's restore got a 404, `rejected` with `statusCode` for any other permanent 4xx on the delete or restore; empty when nothing failed). A group delete that Dispatcharr 0.33+ refused because an M3U account links the group (`400 {"error": "Cannot delete group with M3U account associations"}`, typically a group the run created that a later M3U refresh linked) also carries `refusal: "m3u_account_linked"`, and the UI and MCP name the group and that reason; no other Dispatcharr error text is passed on (bead 3smia). The snapshot restore reports the same refusal the same way, in its own `entities_not_reverted` list, and leaves the group in place without holding the run open (bead ew4p6; before it the refusal was a `failed_channels` entry that held the run open on every retry). Since bead 9bnrd it treats every permanent refusal of a run-created delete that way, with the same classification as this path. A permanent 4xx is every 4xx except 401, 403, 408, 409, 425 and 429 ; those, 5xx and network errors stay retryable. A 400 on a stream-list write is never permanent: Dispatcharr refuses the whole write when one stream in it no longer exists, so the rollback looks the streams up again, lists any it was putting back that are now gone as `stream_deleted`, drops them and sends the write once more; if that still fails, or nothing had vanished, the failure is retryable. When any revert a retry can fix did not land (a `restore_failed`, `remove_failed` or `stream_lookup_failed` stream, or a `delete_failed` or `restore_failed` entity), the run is NOT marked rolled back (bead hjtln.17): the response is still HTTP 200 with every list above, plus `success: false`, `retryable: true` and an `error`, and the journal row reads "Partially rolled back ... ; retry the rollback". Calling the rollback again retries it. The execution records that the rollback is incomplete, with these lists, in `rollback_incomplete` / `rollback_not_reverted` until a retry finishes (bead hjtln.19; see `GET /api/channel-pipeline/executions/{id}`). A retry is idempotent: stream changes are recomputed from each channel's live list, a delete Dispatcharr answers with 404 for the channel's or group's own resource (`/api/channels/channels/{id}/`, `/api/channels/groups/{id}/`) counts as done once the connection check described below passes, a field or number chain the first attempt left halfway resumes (each record whose restore landed is marked `restored_fields`, and `number_restored` for a number, on the run and skipped by the retry, so the next record finds the channel on the value it wrote and is not reported as a later change), and the stream-list restore rewrites the same values. A stream deleted from Dispatcharr (`stream_deleted`), a deleted channel (`channel_deleted`), or a refused write (`rejected`, `remove_rejected`) does not hold the run open, because a retry cannot change it. A modified channel the run created (and the rollback deletes) is not written back. On the snapshot restore (this route with a snapshot, or `/restore-snapshot`), a channel or group the run created that could not be deleted is listed in `failed_channels` and, like a failed channel write there, leaves the run open for a retry, except a delete Dispatcharr refused for good: a permanent 4xx as defined above, classified exactly as on the no-snapshot path (a 401, 403, 408, 409, 425, 429, 5xx or network error stays retryable, and a 404 on the entity's own resource with the connection check passing means it is already gone and counts as removed). No retry can change such a refusal, so the channel or group is left in place and listed in `entities_not_reverted` (`reason: "rejected"`, `statusCode`, and `refusal: "m3u_account_linked"` for a group an M3U account links), and a restore whose other changes all land returns `success: true` and marks the run rolled back (beads ew4p6 and 9bnrd). The journal row then adds ", left N created item(s) in place that Dispatcharr refused to delete (channel 900: HTTP 400; group 77: linked to an M3U account)", naming the first 20. Every snapshot restore result carries `entities_not_reverted` (empty when none). `removed_channels` counts only channels deleted (or already gone). A snapshot channel Dispatcharr reports as not found (deleted since the run) has nothing left to restore: it is listed in `skipped_channels` (`id`, `name`, `reason: "channel_deleted"`, `statusCode: 404`), is not a failure, and does not hold the run open, so a restore whose other channels all land returns `success: true` and marks the run rolled back (bead hjtln.36). "Not found" means a 404 for the channel's own resource (`/api/channels/channels/{id}/`), on every rollback path; a 404 from anywhere else, such as a failed login, is a retryable failure. On every rollback path (the snapshot restore, the no-snapshot rollback, the surgical unmerge, the deletes of channels and groups the run created, and the field writes), each such 404 is trusted only after a one-row read of Dispatcharr's channel list, made for that 404, returns a channel-list page (an object with a `results` list), so a connection that breaks partway through (a proxy that starts answering 404 everywhere) is caught (bead hjtln.39). Once the read fails or returns anything else (a wrong URL prefix 404s every request, a login 404 fails every request), no later 404 in that rollback counts as gone or deleted: it is a retryable failure (`delete_failed`, `restore_failed`, `remove_failed`, or a `failed_channels` entry), so the run stays open for a retry. A base URL with a path (`https://host/dispatcharr`) still matches the resource paths. Any other failed write on the snapshot restore (401, 403, 408, 409, 410, 422, 425, 429, any other 4xx such as a refused stream id, 5xx or a network error) is still in `failed_channels`. A snapshot channel recorded with no channel group (`channel_group_id` null, its group already deleted before the run) is written without `channel_group_id`, so it keeps its current group: Dispatcharr refuses a null group (bead hjtln.38). When Dispatcharr refuses a snapshot channel's write with 400 (it refuses the whole write when a stream, the channel group or the EPG entry it names no longer exists), the restore checks the connection as above and reads those references back: the streams with `POST /api/channels/streams/by-ids/`, the group in the channel group list, the EPG entry at `/api/epg/epgdata/{id}/`. A reference counts as gone only when that read positively shows it absent (the streams and groups as a list of objects with ids that leaves it out, the EPG entry as a 404 on its own URL); the write is then sent once more without it, and the reference is listed in `dropped_references` (`id` and `name` of the channel, `field`: `streams`, `channel_group_id` or `epg_data_id`, `referenceId`, `reason`: `stream_deleted`, `group_deleted` or `epg_deleted`, and `result`, what the channel got instead; bead hjtln.38). A vanished stream is taken out of the list (`result: "removed"`). A vanished group is left out of the write, so the channel keeps its current group, because Dispatcharr refuses a null group (`result: "kept_current"`). A vanished EPG entry is written as `null`, the state the channel would have had without the run (`result: "set_to_none"`). It is not a failure and does not hold the run open. A read that fails or answers in another shape keeps the reference, so a transient error never drops anything; a 400 for which no reference is confirmed gone, and a second write that fails, leave the channel in `failed_channels`. Only the channels whose write landed list their dropped references. The journal row adds ", dropped N reference(s) no longer in Dispatcharr (channel 3 stream 30 removed, channel 4 group 5 kept as current, channel 4 EPG entry 9 set to none)", naming the first 20. `skipped_channels` and `dropped_references` are present on every snapshot restore result (empty when none) and absent from other responses: guard refusals, errors, and the Event Sync cleanup runs that `/restore-snapshot` hands to the rollback. The journal row of a snapshot restore adds ", skipped N not found since the run (channels 12, 15)", naming the first 20 ids and counting the rest. Every journal page is read. If the legacy path cannot read the run's stream journal in full, it refuses before any write (`success: false`, status unchanged) so the rollback can be retried; a channel the rollback itself deleted is not checked or listed. Only one rollback or snapshot restore (this route or `/restore-snapshot`) of an execution runs at a time (bead hjtln.20): while one is in flight, another request for the same execution gets 409 with a detail saying a rollback of that execution is already in progress, and changes nothing, writes nothing to Dispatcharr and adds no journal entry. Since bead hjtln.26, at most one rollback or snapshot restore runs at all: while one is in flight for another execution, the request gets 409 with a detail saying another rollback (naming that execution) is in progress, and likewise changes nothing. A rollback or snapshot restore of a run that has not finished (status `running` or `pending`) also gets 409, with a detail saying the execution is still running, and likewise changes nothing (bead hjtln.22). A run cut off by a graceful shutdown is marked `interrupted` (GH #1206), and one cut off by a crash or hard kill is marked `abandoned` when ECM starts; either can then be rolled back. Reverts and runs exclude each other pipeline-wide (bead hjtln.26): while ANY pipeline run is in flight (a live or dry run from `/run`, `/run-selected`, `/rules/{id}/run` or `/run/commit`, a scheduled run, or the run after an M3U refresh), a rollback or snapshot restore gets 409 with a detail saying a pipeline run is in progress, and while a planned run's replay compensation is still writing, 409 with a detail saying the compensation is still writing; in both cases nothing changes and nothing is journaled. Runs do not exclude each other |
| `POST /api/channel-pipeline/validate` | Validate a rule definition |
| `GET /api/channel-pipeline/export/yaml` | Export all rules as YAML |
| `POST /api/channel-pipeline/import/yaml` | Import rules from YAML. A body that does not parse answers 400 "Invalid YAML: <problem> (line L, column C)": the parser's problem, scrubbed, and its 1-based position, with no quoted snippet of the input |
| `GET /api/channel-pipeline/schema/conditions` | Get available condition types |
| `GET /api/channel-pipeline/schema/actions` | Get available action types. Each type's `params` map lists the parameters it takes; it is not a wrapper to send. `wire_format` describes the shape to send (flat) with an example; see "Action shape" below |
| `GET /api/channel-pipeline/schema/template-variables` | Get available template variables |
| `GET /api/channel-pipeline/lint-findings` | Read-only view of saved Channel Pipeline rules that fail the current write-time linter (bd-eio04.7) |
| `POST /api/channel-pipeline/rules/analyze` | Run the advisory rule analyzer over the rules currently in the DB; returns warnings only (saves are never blocked) |
| `POST /api/channel-pipeline/rules/analyze/from-bundle` | Run the analyzer over `rules.yaml` inside an uploaded debug-bundle `tar.gz`; never touches the DB, so it is safe for support diagnosis of any user's bundle. Admin-gated (`RequireAdminIfEnabled`, which admits the MCP key) since 0.18.2-0277, before the body is read: the upload is spooled and inflated, so it costs disk and memory. See `docs/channel_pipeline_rule_analyzer.md` |
| `POST /api/channel-pipeline/debug-bundle` | Start a diagnostic-bundle build; always requires an authenticated human admin, including when general authentication is disabled. Anonymous callers, non-admins, and the MCP service principal are refused. Returns `{job_id, status: "running"}` immediately and dispatches a supervised background task. The initiating admin owns the job. A second request from that admin while the build is running returns the existing job id; another admin receives `409` instead of joining the job or starting another RAM-intensive build. |
| `GET /api/channel-pipeline/debug-bundle/{job_id}` | Poll or download a bundle owned by the authenticated human admin who started it. Other principals receive `404`. Returns JSON status while running, JSON `{status: "failed", error}` on failure, or the `tar.gz` (`application/gzip`) attachment when ready (obfuscated channels, rules, normalization rules, streams, probe stats, settings, task schedules, logs). `logs.txt` contains the oldest-to-newest persistent window, bounded to the newest 50 MiB; it falls back to the ring when no persistent data is available. A degraded persistent snapshot also adds `logs-ring-fallback.txt`. `manifest.json.log_members` records sources, timestamps, counts, applied rotation settings, saturation and truncation. Completed artifacts use private temporary files rather than retained in-memory byte strings. A job is evicted after a successful read or by its independent 30-minute expiry timer. Jobs do not survive a restart: shutdown deletes their files, and startup deletes any older than an hour that a killed process left. |
| `GET /api/channel-pipeline/fuzzy-preview` | Paginated, write-free scored fuzzy match preview across given channel groups (bead jnzst, v0.17.3-0006). Admin-gated. See notes below. |
| `POST /api/channel-pipeline/event-sync-preview` | Event Sync dry-run: match secondary-group streams against live master channels with ZERO writes (bead ti939.1.4). Admin-gated. See notes below and `docs/event_sync.md`. |

**Action shape (GitHub #1055).** A rule's `actions` are flat objects: `type`
plus that type's parameters as sibling keys, for example
`{"type": "create_channel", "name_template": "{stream_name}", "group_id": 12, "if_exists": "merge", "channel_number": "1000-1299"}`.
Every response returns them flat. The nested form
`{"type": "create_channel", "params": {...}}` is still accepted by create,
update, YAML import, the YAML editor, `/validate` and `/rules/analyze-body`,
and is stored flat. A key given both at the top level and inside `params`
with different values is rejected: create, update, the YAML editor and
`/rules/analyze-body` answer 422, `/validate` reports it in `errors`, and YAML import lists
it under that rule's `errors`. Rules stored nested by an earlier release are
flattened when ECM starts (top-level value kept on a conflict; one
`auto_creation` journal entry per repaired rule), and are read flat even
before that.

**Create Channel event date window (GitHub #1223).** A `create_channel`
action takes two optional keys. `event_date_window` (boolean, default `true`):
a stream whose name carries an event date more than one day before today, or
more than `event_lookahead_minutes` after the start of today, creates no
channel. `event_lookahead_minutes` (integer 0 to 5256000, default 129600 = 90
days; `null` means the default). Dates are read in the Settings timezone. The
execution log (dry run and real run alike) records each skipped stream with an
action of `type: "event_date_window"`, a `"Skipped: event date ..."`
description and an `event_window` object (`status` is `after_window` for a past
event or `before_window` for one beyond the look-ahead; `now`, `event_start`,
`opens_at`, `closes_at` are timezone-aware ISO 8601 times; `date_text` is the
text the date was read from). A dry run also lists it in `dry_run_results`
with `would_create: false`. They count toward the run's
`streams_skipped` total, not `streams_matched`. Invalid values are rejected at save time.

**Create Channel event schedule (GitHub #1224).** Three more optional keys on a
`create_channel` action, each an integer number of minutes or `null` (unset).
With neither `event_show_before_minutes` nor `event_remove_after_minutes` set,
the window above is unchanged. The event's start is the date plus a clock time
read right after it (`20:00`, `8:15 PM`, `8pm`, optionally followed by
ET/CT/MT/PT, their standard/daylight forms, UTC or GMT; otherwise the Settings
timezone); a date with no time starts at local midnight and ends at the end of
that local day.

| Key | Range | Meaning |
|-|-|-|
| `event_show_before_minutes` | 0 to 5256000 | The window opens this long before the start, replacing `event_lookahead_minutes`. Before it opens no channel is created. |
| `event_duration_minutes` | 1 to 10080, default 180 | The assumed event length; the end is start plus this. Ignored for a name with a date but no time: that is an all-day event whose end is the next local midnight (the real one on a DST change day). |
| `event_remove_after_minutes` | 0 to 43200 | The window closes this long after the assumed end, replacing the 2-day grace. The stream then no longer counts for the rule, so Pass 4 removes its channel per `orphan_action`. |

With a schedule key set, each `event_window` object in the execution log also
carries `appears_at`, `ends_at`, `removes_at` (ISO 8601), `time_read` (whether
a time was read) and `reason` (`not_yet_open` or `event_ended` for a skip). A
skipped stream's description names when its channel appears (`"Not yet: ...
appears at ..."`) or that the event ended (`"Event ended: ..."`). Pass 4
removals it causes append the reason to the orphan entry's description (`event
ended (...)`, or `event moved later (...)` for a postponed event) and write an
`auto_creation` journal entry, `action_type` `event_window_remove`;
window-driven creates write `event_window_create`. With `orphan_action`
`none`, the channel is kept and the log gets an `event_window_kept` entry. A
dry run adds `event_window` to each affected `dry_run_results` row and one row
per warning with `event_schedule_warning: true` and a `warning_code`
(`event_schedule_needs_rule_schedule`: ECM does not run rules at event times;
`event_schedule_orphan_cleanup_none`: nothing will be removed). A prepared
MCP run plan ignores the verdicts' observational `now` when it is checked for
drift at commit.

**Previewing pending-merge deferrals (`preview_trigger`, GitHub #1018).** Only
the unattended M3U-refresh run defers channel creation behind the Pending Merges
queue, so a plain dry run (trigger `api`) predicts creation for those streams,
correctly for a live API run. Send `{"dry_run": true, "preview_trigger":
"m3u_refresh"}` to get the refresh's decision instead. The engine runs the same
matcher, threshold and §D5 queue lookup as the live hook, read-only: no
`pending_merges` or journal row is inserted, updated, dismissed or resolved. The
execution is recorded with `mode: "dry_run"` and `triggered_by: "m3u_refresh"`.
A predicted deferral appears as:

- a `dry_run_results` entry with `would_create: false`, `would_defer: true`
  and `pending_merge_id` set to the existing blocking row, or `null` when the
  refresh would insert a new row. Its `action` text starts with `PREDICTED`.
- `pending_merge_deferred: true` / `pending_merge_id` on the `create_channel`
  action in the execution log. A live run writes the same two fields, so the
  preview and the run can be compared stream by stream.
- a `warnings` entry of type `pending_merge_deferral_predicted` carrying
  `stream_count`, `action_count`, `pending_merge_ids`, `new_row_count` and an
  operator-ready `message` that starts with `PREDICTED`.

`preview_trigger` without `dry_run: true`, or with any value other than
`m3u_refresh`, is rejected with 422.

On `POST /run` a refresh preview without `rule_ids` is scoped to the rules the
unattended refresh executes: enabled standard rules with `run_on_refresh`, and
enabled Event Sync rules with `auto_run: true`, each inside its active date
window (the same selector the refresh task uses). The `202` body then includes
the resolved `rule_ids`. When no rule qualifies the request is refused with
`409` and `detail.code = "no_refresh_rules"`; it never falls back to running
every enabled rule. An empty `rule_ids` list is scoped the same way as an
omitted one. The preview also honours the refresh task's own gates: if the
auto-creation task is disabled, or run-on-refresh is suppressed (tripped
circuit breaker or `ECM_DISABLE_RUN_ON_REFRESH`), it is refused with `409` and
`detail.code = "refresh_suppressed"` and a readable reason; and if the task is
limited to specific M3U accounts, the preview is limited to the same accounts.
A non-empty `rule_ids` list is honoured as given, without these gates.

On a dry run, `pending_merges_added`, `pending_merge_stream_count` and
`pending_merge_deferred` are **predicted** counts, not applied work: nothing was
queued or deferred. Treat them as live-run counters only when `mode` is not
`dry_run`. The prediction is advisory: a concurrent live run can insert the
blocking row before the preview's answer is acted on.

Execution history is ordered by newest `started_at`, then newest execution `id`
when timestamps tie. `limit` defaults to 50 and accepts 1 through 500; `offset`
defaults to 0. The same filters and ordering are applied before pagination, and
`total` reports the number of matching executions before the page is sliced.

To read a run's per-stream log, request
`GET /api/channel-pipeline/executions/{id}?include_log=true`. Log responses are
bounded to 500 entries by default and at most. The following optional parameters
are applied to the stored log before `log_offset` and `log_limit`:

| Parameter | Contract |
|-|-|
| `log_search` | Case-insensitive literal substring of `stream_name`, maximum 200 characters. `%`, `_`, and other punctuation have no wildcard meaning. |
| `log_categories` | Comma-separated unique values from `created`, `merged`, `updated`, `removed`, `excluded`, `skipped`, `assigned`, and `errors`. Multiple values use OR semantics. Unknown, empty, or duplicate values return 422. |
| `log_limit` | Page size from 1 through 500; default 500. |
| `log_offset` | Zero-based offset in the persisted log order; default 0. |

With `include_log=true`, the response adds `execution_log_total`,
`execution_log_filtered_total`, `execution_log_filter_counts`,
`execution_log_limit`, and `execution_log_offset`. Category counts describe the
complete stored log, not only the returned page, so clients can keep filter
controls stable while paging or searching. The existing per-run retention
setting still determines what was stored: server filtering cannot recover live
run entries omitted by the execution-log memory safety cap.

Selected-rule runs use the same asynchronous `202 Accepted` and execution polling
contract as run-all and single-rule runs. The server ignores client submission
order. The accepted selection, audit outcomes, and display order are canonical:
ascending `priority`, then ascending rule `id` as the stable tie-break. That
canonical order is not the temporal phase order when kinds interleave by
priority. Processing always runs the selected Standard phase first, followed by
the selected Event Sync phase; Event Sync rules retain their canonical positions
in the outcome list rather than being regrouped for display. Execution responses
identify these rows with `run_scope: "selected"` and include
`selected_rule_integrity`, `selected_rule_ids`, and one
`selected_rule_outcomes` entry per rule. Each outcome retains the worker-start
rule name and kind, terminal status, kind-appropriate matched/attached count,
error count, and any skip or cap reason. A malformed non-null audit payload
remains selected scope with
`selected_rule_integrity: "corrupt"`; it is never presented as a zero-rule run.
Executions started by an exact schedule use `triggered_by: "scheduled_selected"`
and also expose `scheduled_task_id` and `schedule_id`; these origin fields are
`null` for other execution sources.

Selected executions checkpoint only phase-sized lifecycle transitions. All
selected Standard children become `running` together when Standard processing
starts and receive their derived terminal outcomes together before Event Sync
starts. Event Sync children transition to `running` immediately before their own
attempt and to a derived terminal outcome before the next Event Sync rule. This
avoids per-action database writes while preserving completed work across a later
fatal error. On fatal finalization, the active child becomes `interrupted`, future
children become `not_run`, and already-terminal children remain unchanged.

Validation is fail-closed and atomic at both request acceptance and worker start:
an empty, duplicate, unknown, disabled, inactive, or invalid member is never
silently dropped, and a stale selection is never widened into run-all. The
worker-start validation is the execution snapshot boundary. Rule edits committed
before that fresh load apply to the run; edits committed after it do not alter or
cancel the detached definitions already being executed. The worker takes this
snapshot before any Dispatcharr reads.

For an explicit broad Channel Pipeline schedule, send
`parameters: {"run_all_rules": true}` to the Scheduled Tasks schedule API
(`/api/tasks/auto_creation/schedules`). Do not combine this with `rule_ids`.
Due executions use `triggered_by: "scheduled_all"`; Run Now with that schedule's
ID uses `manual`. Both request the full enabled, active rule set, without the
refresh flag or watermark requirement. Existing parameterless schedules retain
their refresh-only poll behavior, including the built-in 60-second poll. Exact
`rule_ids` schedules keep the selected execution contract above.

---

### `GET /api/channel-pipeline/fuzzy-preview`

Returns scored `(stream, channel)` pairs for the given channel groups using the same backend scoring core and admission policy used by `merge_streams` rules with `loose_name_match + min_score`. Zero writes: inspection only.

**Authentication:** `RequireAdminIfEnabled` (admin token required when auth is enabled).

**Query parameters:**

| Parameter | Type | Required | Default | Description |
|-|-|-|-|-|
| `group_ids` | list of integers | Yes | none | Channel-group IDs to scope the preview to. Non-empty; no duplicates; no negatives; max 25 groups. An empty list is rejected (`400`). |
| `min_score` | float [0.0–1.0] | Yes | none | Minimum score to include a triple. May be below the `CONFIDENCE_FLOOR` (0.60). The preview deliberately exposes sub-floor scores for inspection. An M1 callsign `conflict` is never returned regardless of `min_score`. |
| `allow_no_callsign` | boolean | No | `false` | Q1 opt-in. When `true`, a no-callsign (`"absent"`) pair is admissible at score ≥ 0.90 (`NO_CALLSIGN_FLOOR`). Default `false` requires a parseable callsign on both sides. |
| `page` | integer ≥ 1 | No | `1` | Page number. |
| `page_size` | integer 1–200 | No | `50` | Results per page. |

**DoS ceilings:** the N×M scoring pass is bounded. The endpoint processes at most 2,000 streams and 2,000 channels total across all requested groups. When a ceiling is hit the response includes `"truncated": true`.

**Response: `200 OK`**

```json
{
  "triples": [
    {
      "stream_id": 1042,
      "stream_name": "WI | WBAY CBS Green Bay HD",
      "channel_id": "a1b2c3d4-e5f6-...",
      "channel_name": "WBAY",
      "score": 0.9412,
      "callsign_verdict": "match",
      "signal": "fuzzy-with-callsign"
    }
  ],
  "total": 47,
  "page": 1,
  "page_size": 50,
  "total_pages": 1,
  "min_score": 0.7,
  "truncated": false
}
```

Each `triples` entry is a `ScoredTriple`:

| Field | Type | Description |
|-|-|-|
| `stream_id` | integer | ECM stream ID |
| `stream_name` | string | Raw stream name (not the LOCALS-cleaned form) |
| `channel_id` | string | Dispatcharr channel UUID |
| `channel_name` | string | Raw channel name (not the cleaned form) |
| `score` | float | Normalized score in [0.0, 1.0], rounded to 4 decimal places |
| `callsign_verdict` | string | `"match"`: both sides parsed a callsign and they agree; `"absent"`: at least one side had no parseable callsign |
| `signal` | string | Which scoring rung produced the score: `"callsign-exact"`, `"tvg_id-override"`, `"fuzzy-with-callsign"`, or `"fuzzy-no-callsign-floor"` |

Triples are sorted highest score first; ties break on `stream_id` then `channel_id` (deterministic).

**Admission policy.** The endpoint applies the shared `is_admissible` policy from `services.dedup_matcher`:

- `"conflict"` verdict (M1 callsign hard-reject): never returned, even at `min_score == 0`.
- `"absent"` verdict: returned only when `allow_no_callsign=true` and `score >= 0.90`.
- `"match"` verdict: returned when `score >= min_score`.

This is the same policy the `merge_streams` rule executor applies, so the preview shows exactly what a rule would do.

**Example:**

```bash
curl -X GET \
  "http://localhost:6100/api/channel-pipeline/fuzzy-preview?group_ids=14&group_ids=22&min_score=0.7&allow_no_callsign=false&page=1&page_size=50" \
  -H "Authorization: Bearer TOKEN"
```

---

### `POST /api/channel-pipeline/event-sync-preview`

Event Sync (epic ti939) dry-run: parses and scores every secondary-group stream against the master group's live channels using the exact resolver the attach path uses (`backend/services/event_sync_resolver.py` → `backend/services/event_sync_matcher.py`), so preview scoring and attach scoring cannot diverge. **Zero writes**: no merges, no channel mutations, and Dispatcharr group settings are never toggled. Feature guide: `docs/event_sync.md`.

**Authentication:** `RequireAdminIfEnabled` (admin token required when auth is enabled).

**Request body: exactly one of:**

| Field | Type | Meaning |
|-|-|-|
| `rule_id` | integer | Preview a saved event_sync rule (`404` if missing, `400` if the rule has no `event_sync_config`). |
| `event_sync_config` | object | Preview an inline config before saving (validated by the same `validate_event_sync_config` rail set as rule save; validation errors return `400` with teaching messages). |

**Response: `200 OK`.** A pre-flight failure does NOT fail the preview; the operator must see the misconfiguration alongside the match results.

| Key | Contents |
|-|-|
| `preflight` | `{ok, failures[]}` from the read-only group-settings check (master auto-sync ON, secondaries OFF, groups exist). |
| `summary` | `secondary_streams`, `would_attach`, `ambiguous_skipped`, `unmatched`, `parse_failed` (the four dispositions sum to `secondary_streams` and reconcile exactly with `streams`), plus `master_channels` / `master_channels_unparsed`, plus the ti939.3.2 review-queue context: `would_attach_via_review` (subset of `would_attach` reached via a prior review accept) and `candidates_pending_review` (rendered candidate pairings currently awaiting review). |
| `streams` | One row per secondary stream: raw name, provider, group, parsed title + start, disposition, `ambiguous_reason` (`contested_top_candidates`, the ti939.2.1 contested rail, or `top_candidate_ambiguous_band`; `null` otherwise), `attach_source` (`"threshold"` \| `"review_queue"` when the disposition is `would_attach`, else `null`, ti939.3.2), `would_attach_master` (name + current channel id, re-resolved this call), and up to 10 scored candidates (master name/id, parsed title/start, score, band, team-token verdict, time delta, machine-readable reject reason, and `review_status`: `pending`/`accepted`/`rejected`/`null` queue marker for that exact pairing, populated only when previewing a saved rule). |
| `unmatched_streams` | Streams with no master in the time window (the master-as-ceiling visibility hedge). On promotion-enabled configs (bead ti939.4.1) each row is annotated with `would_promote`, `promote_action` (`create` \| `attach_existing`), `promote_channel_name`, and `promote_capped`. |
| `parse_failures` | Failures grouped by `(group, reason)` with counts and sample names. A silently broken pattern is loud here. |
| `unparsed_master_channels` | Master channel names with no complete parsed identity (they can never be attach targets). |
| `truncated` | `true` when the fetch ceilings (2,000 streams / 2,000 channels) were hit. |
| `promotion` | **Present ONLY when the config carries `promote_unmatched: true`** (bead ti939.4.1, absent otherwise, and `summary` then also carries `would_promote` / `would_promote_streams`): the promotion plan `{enabled, target_group_id, would_promote, would_promote_streams, would_create, would_attach_existing, cap, capped, cap_overage, units[]}` where each unit is `{channel_name, action, event_key, dateless, existing_channel_id, streams[]}`. Computed by the SAME planner a live run executes (`services/event_sync_promote.py`), so preview equals run on unchanged data. See `docs/event_sync.md` → "Promoting unmatched events". |

**Example:**

```bash
curl -X POST "http://localhost:6100/api/channel-pipeline/event-sync-preview" \
  -H "Authorization: Bearer TOKEN" -H "Content-Type: application/json" \
  -d '{"event_sync_config": {"master_group_id": 12, "secondary_group_ids": [34, 56]}}'
```

MCP mirror: the `preview_event_sync` tool (`mcp-server/tools/channel_pipeline.py`) wraps this endpoint for headless use.

---

`POST /api/channel-pipeline/rules/bulk-update` applies the same partial update to every rule in `rule_ids` in a single transaction. Send only the fields you want to change; omitted fields are left as-is per rule.

**Request body:**

```json
{
  "rule_ids": [12, 14, 17],
  "enabled": true,
  "priority": 5,
  "merge_streams_remove_non_matching": true
}
```

- `rule_ids` (required): `1..500` distinct rule IDs. Empty list, missing list, or duplicates return `400`.
- Scalar fields accepted (any subset): `name`, `description`, `enabled`, `priority`, `m3u_account_id`, `target_group_id`, `run_on_refresh`, `stop_on_first_match`, `sort_field`, `sort_order`, `probe_on_sort`, `sort_regex`, `stream_sort_field`, `stream_sort_order`, `quality_tie_break_order`, `quality_m3u_tie_break_enabled`, `normalization_group_ids`, `skip_struck_streams`, `orphan_action`, `match_scope_target_group`.
- `merge_streams_remove_non_matching` (bulk-only convenience field): when set, every `merge_streams` action on every targeted rule is rewritten with this `remove_non_matching` flag. Rules with no `merge_streams` action are unaffected.
- **Rejected fields (`422 Unprocessable Entity`):** `conditions`, `actions`. Per-rule logic edits must go through `PUT /api/channel-pipeline/rules/{id}` so silent payload drops can't lose intent at scale (bd-gjoe5). The error message names the offending field.
- At least one mutating field is required alongside `rule_ids`; otherwise `400 "No fields to update"`.
- If any `rule_ids` entry doesn't exist, the entire batch aborts with `404 "Rules not found: [...]"` and no rows are written.
- `sort_regex` is run through the Channel Pipeline regex linter before any DB work (bd-eio04.7); a failing pattern returns `400` with the linter findings.

**Response: `200 OK`**

```json
{
  "rules": [
    { "id": 12, "name": "...", "enabled": true, "priority": 5, "...": "..." },
    { "id": 14, "name": "...", "enabled": true, "priority": 5, "...": "..." },
    { "id": 17, "name": "...", "enabled": true, "priority": 5, "...": "..." }
  ],
  "updated_count": 3
}
```

`rules` is the full post-update `to_dict()` for every rule in `rule_ids` (in input order), built directly from the in-memory ORM instances after `commit()`: no per-rule round-trip. `updated_count` always equals `len(rule_ids)` on success, including rules where the requested values matched the current state (no-op rules are still returned but do not emit a journal entry; see below).

**Performance contract (bd-bh1hh):** the handler issues a single `SELECT ... WHERE id IN (rule_ids)` rather than N per-id queries, and skips per-rule `session.refresh()` after commit because the affected scalar columns have no DB-side defaults or triggers. At `max_length=500` this collapses what was previously ~1000 round trips into 2 (1 SELECT + 1 commit).

**Audit trail / `batch_id` correlation contract (bd-91mcq):** every bulk-update writes **N per-entity journal rows**, one row per rule whose state actually changed, all sharing a single 8-character `batch_id` (UUID4 prefix). Rules where no scalar column changed and `merge_streams_remove_non_matching` was either omitted or already at the requested value are skipped (no-op rules emit no journal row). Each row uses `category="auto_creation"`, `action_type="bulk_update"`, and carries the per-rule before/after diff in `before_value`/`after_value`.

To reconstruct one batch:

- **Preferred:** call `GET /api/journal?batch_id=<id>` (added in bd-s4sph). The handler applies an exact-match filter against `JournalEntry.batch_id`, hitting `idx_journal_batch_id` (added in bd-dmu8w) for an indexed lookup. The response is the standard paginated journal payload: every row will carry the same `batch_id`. An unknown `batch_id` returns an empty result set (not `422`); the parameter is purely a filter.
- For ad-hoc forensic queries directly against the database, the same index is reachable from SQL:
  ```sql
  SELECT id, timestamp, entity_id, entity_name, before_value, after_value
  FROM journal_entries
  WHERE batch_id = '1a2b3c4d'
  ORDER BY timestamp;
  ```
- Every journal row returned by `GET /api/journal` already includes `batch_id` in its body, so client-side grouping by `batch_id` from a broader query is also supported (pagination caveats apply on large windows).
- The `search` parameter does an `ILIKE %term%` on `entity_name` and `description` and can complement `batch_id` (e.g., narrow a batch to rules whose name matches a substring). The two filters compose with `AND` semantics.

**Normalization interaction:** `normalization_group_ids` is an accepted scalar field, so bulk-update can reassign normalization groups across many rules in one call. The list is stored as-is (deduplicated and sorted): IDs are **not** verified against `NormalizationRuleGroup` at write time, matching the behavior of `PUT /api/channel-pipeline/rules/{id}`. See [`docs/normalization.md`](normalization.md) for the full normalization model and how groups feed the Channel Pipeline.

## Cache

| Endpoint | Description |
|-|-|
| `POST /api/cache/invalidate` | Invalidate cached data (optional prefix filter) |
| `GET /api/cache/stats` | Get cache statistics |

## TLS

| Endpoint | Description |
|-|-|
| `GET /api/tls/status` | Get TLS configuration status |
| `GET /api/tls/settings` | Get TLS settings |
| `POST /api/tls/configure` | Configure TLS settings |
| `POST /api/tls/request-cert` | Request Let's Encrypt certificate (DNS-01 challenge) |
| `POST /api/tls/complete-challenge` | Complete pending DNS challenge |
| `POST /api/tls/upload-cert` | Upload custom certificate and key |
| `POST /api/tls/renew` | Manually trigger certificate renewal |
| `DELETE /api/tls/certificate` | Delete certificate and disable TLS |
| `POST /api/tls/test-dns-provider` | Test DNS provider credentials |
| `POST /api/tls/https/start` | Start HTTPS server |
| `POST /api/tls/https/stop` | Stop HTTPS server |
| `POST /api/tls/https/restart` | Restart HTTPS server |
| `GET /api/tls/https/status` | Get HTTPS server status |

**Session transport (bead `enhancedchannelmanager-04c0u.9`).** When ECM terminates
TLS, browser authentication cookies are `Secure`, `HttpOnly` and `SameSite=Lax`, and
the HTTP listener does not establish or refresh authenticated browser sessions:
`POST /api/auth/login`, `POST /api/auth/dispatcharr/login` and `POST /api/auth/refresh`
answer `403` there with a message naming the HTTPS address and both recovery options.
The refusal is scoped to exactly that configuration: ECM terminating TLS, break-glass
closed, a cleartext request, no `https://` `public_base_url`, and positive evidence of
an HTTPS listener (`cert.pem`/`key.pem` present, or the listener running). A
reverse-proxy deployment is unaffected, and neither is an instance whose
`tls_settings.json` has become unreadable without ever having had a certificate.
Cookies still carry `Secure` there, but sign-in is not refused, so a filesystem fault
cannot lock every account out.

**Activation revokes pre-activation sessions.** Whenever an instance goes from not
terminating TLS to terminating it, every existing `UserSession` is revoked and every
user's `auth_epoch` is bumped, so a browser holding a pre-activation non-`Secure`
`refresh_token` cannot keep replaying it. This is a one-time forced sign-out and it
applies to every route that can cause the transition: `POST /api/tls/configure`
(switching `enabled` on with a certificate already present), `POST /api/tls/request-cert`
and `POST /api/tls/complete-challenge` (landing the certificate an already-enabled
instance was waiting for), `POST /api/tls/upload-cert` (which does both at once) and
`POST /api/tls/renew` (which will issue a first certificate if none exists). Enabling
TLS before any certificate exists is not an activation and does not revoke anything.

**Break-glass.** `allow_http_session_cookies` is an explicit setting exposed by
`GET /api/tls/settings` and `POST /api/tls/configure`; a locked-out operator can
instead set `ECM_ALLOW_HTTP_SESSION_COOKIES` to `1`/`true`/`yes`/`on` for one recovery
restart (any other value, including the `false` that `docker-compose.yml` ships, leaves
protection on). Both work regardless of `public_base_url`, and both permit plaintext
session theft, so they must be disabled once HTTPS is repaired. Both are reported by
`GET /api/tls/status` as `allow_http_session_cookies`,
`http_session_cookies_env_override` and `session_cookies_plaintext`, and ECM logs a
warning at startup, on the first cookie the hatch downgrades, and whenever
`POST /api/tls/configure` changes the stored flag. `session_cookies_plaintext` is true
whenever either hatch is open **and** something would otherwise have protected the
cookies (ECM's own TLS or an `https://` `public_base_url`). That is the same condition
the downgrade warning is emitted on, so the log and the API cannot disagree.
It stays false on a plain-HTTP install with no proxy and no TLS, where the hatch costs
nothing.

On `POST /api/tls/configure`, `allow_http_session_cookies` is **preserve-on-omit**: a
request that does not carry the field leaves the stored value unchanged. A client that
does not know the field cannot turn the hatch on, so it must not be able to turn it off
either.

**Header trust.** ECM trusts a configured HTTPS `public_base_url` for reverse-proxy
cookie policy. ECM's own policy code does not consult `X-Forwarded-Proto`,
`X-Forwarded-Host` or `Forwarded`; note that uvicorn's `ProxyHeadersMiddleware` is
enabled by default and, for clients within `FORWARDED_ALLOW_IPS` (default
`127.0.0.1`), may itself rewrite `scope['scheme']` before any ECM code runs.

**HSTS** is emitted only by ECM's direct HTTPS listener, as
`max-age=31536000` with no `includeSubDomains` and no `preload`. Per RFC 6797 §8.3 the
pin is host-scoped and port-agnostic, so visiting the HTTPS listener also force-upgrades
the plaintext listener on that hostname for a year; see the recovery notes in
`README.md` (Port Configuration) for how to reach the HTTP port once a pin exists. ECM
does not redirect the always-on HTTP port because the HTTPS listener may use a
different port or be unavailable during recovery.

**Authorization (bead `enhancedchannelmanager-9kwzp.11`):** every route above requires an admin when authentication is enabled. `GET /api/tls/status` and `GET /api/tls/https/status` disclose no credential material and accept the static MCP API key. The other eleven refuse it with `403`, because they manage certificate and private-key material, the DNS-provider credentials that issue it, the HTTPS listener that serves it, or (for `GET /api/tls/settings`) a response carrying masked credential fragments. Use an operator admin JWT for those.

**Auth-disabled instances (beads `enhancedchannelmanager-jy006` and `enhancedchannelmanager-2u4e0`):** this paragraph used to end "all of these gates no-op while `require_auth` is false or setup is incomplete, so first-run and auth-disabled instances are unaffected." That is no longer true of eleven of the thirteen routes. Everything above except `GET /api/tls/status` and `GET /api/tls/https/status` requires an authenticated human admin even while `require_auth` is false, on any instance that already holds an operator identity: the ten certificate/key-material routes under `jy006`, and `POST /api/tls/test-dns-provider` under `2u4e0`, which closed the whole twelve-route connection-test family on the credential-oracle axis. An instance with no operator identity (genuine first run, or a headless auth-disabled deployment that never created a user) still reaches all thirteen anonymously. See `docs/auth_middleware.md` → "What `require_auth: false` permits" for the full rule and the other surfaces it covers.

## Cron

| Endpoint | Description |
|-|-|
| `GET /api/cron/presets` | List cron schedule presets |
| `POST /api/cron/validate` | Validate a cron expression |

## Dummy EPG

| Endpoint | Description |
|-|-|
| `GET /api/dummy-epg/profiles` | List dummy EPG profiles |
| `POST /api/dummy-epg/profiles` | Create dummy EPG profile |
| `GET /api/dummy-epg/profiles/{id}` | Get dummy EPG profile |
| `PATCH /api/dummy-epg/profiles/{id}` | Update dummy EPG profile |
| `DELETE /api/dummy-epg/profiles/{id}` | Delete dummy EPG profile |
| `POST /api/dummy-epg/generate` | Generate dummy EPG data |
| `POST /api/dummy-epg/preview` | Preview dummy EPG output |
| `POST /api/dummy-epg/preview/batch` | Batch preview dummy EPG (zero-write). Each result also carries `event_sync_start_valid`: true only when the Event Sync matcher would build a real start time from the captured groups (valid month, hour ≤ 23, real calendar date; never guessed) |
| `GET /api/dummy-epg/xmltv` | Get combined XMLTV output |
| `GET /api/dummy-epg/xmltv/{id}` | Get XMLTV output for a profile |
| `GET /api/dummy-epg/profiles/export/yaml` | Export profiles as YAML |
| `POST /api/dummy-epg/profiles/import/yaml` | Import profiles from YAML |
| `GET /api/dummy-epg/lint-findings` | Read-only view of saved dummy-EPG templates that fail the current write-time linter (bd-eio04.7) |

**Authorization (bead `enhancedchannelmanager-f88y3.8`):** profile create, update and delete, `/profiles/import/yaml` and `/generate` require an admin when authentication is enabled (`401` anonymous, `403` non-admin). The reads, the XMLTV feeds, the YAML export and both `/preview` routes stay open. The MCP service principal passes the gate, subject to its capability matrix. With `require_auth` false nothing changes.

`POST /api/dummy-epg/preview` accepts the full profile config plus:

- `include_trace: bool`. When true, the response carries a `traces` dict keyed by template field (`title_template`, `description_template`, …). Trace entries describe literals, placeholders (with per-pipe input/output), and conditionals (taken/skipped + branch kind).

Both preview endpoints are zero-write **and** zero-read: the request carries
everything the engine needs.

> **Removed: `/api/lookup-tables` (bead `enhancedchannelmanager-70u0r.1`).** The
> five CRUD endpoints, the `inline_lookups` / `global_lookup_ids` preview
> request fields, and the `{key|lookup:<name>}` template pipe are all gone, as
> is the `lookup_tables` table (Alembic revision `0041`, destructive). The
> preview endpoints ignore the two retired fields rather than rejecting them, so
> a stale cached client keeps working. See
> [Lookup Tables retired](user_guide/epg/lookup-tables-retired.md).

## Backup & Restore

The Backup & Restore subsystem (v0.18.0, ADR-012) exposes two tiers of endpoints: the **DBAS artifact** path (new-format v0.18.0, full 12-category round-trip) and the **legacy ZIP/YAML** path (no full Dispatcharr round-trip; still produced and restorable on current builds). All endpoints require admin authentication unless noted.

### DBAS artifact endpoints (v0.18.0+)

These endpoints operate on the new-format `.zip` artifacts produced by the `dbas_backup` task. They cover the full 12-category Dispatcharr + ECM configuration.

A **standard** artifact (the default, unencrypted one) is fully redacted: it carries no value that identifies or authenticates against a third-party service, and no ECM authentication state. Three rules run in one place over every category, and all three are needed because none is complete alone:

1. **Credential-class key names** (`_REDACT_KEYS`), matched case-insensitively against dict keys.
2. **Provider identity keys** (`username`), applied by default so a new caller fails closed. Exactly one category is exempt, `dispatcharr_users`, whose username names the operator's own Dispatcharr instance and is the natural key its importer creates and collision-checks on.
3. **A value-level URL credential scrub**, catching credentials in a URL's userinfo or query string wherever they appear. A URL carrying no credential is left intact, because the restore needs the address.

The artifact's `journal.db` member additionally carries only an allowlist of configuration tables; every other table is dropped and the file is `VACUUM`ed. Alert methods remain, but a standard artifact redacts the ntfy topic and access token and exports no credential-verifiable destination marker. If the destination already has an authenticated ntfy target, a restore that replaces `journal.db` leaves both values unset for operator re-entry. A same-instance unauthenticated target may retain only its local topic when the restored row has the same ID, method type, and server and the local target has no token. The cred-carrying **encrypted** artifact (`include_credentials`, ADR-012 D12) is unaffected by this redaction: the identity keys join its preserve set, the URL scrub is off on that path, and its `journal.db` is a byte-for-byte copy, including ntfy topic and token. Encryption alone does not carry credentials; `include_credentials` does, and it requires a passphrase.

| Endpoint | Description |
|-|-|
| `POST /api/backup/restore-dbas` | Upload and restore a DBAS artifact (streaming, max 2 GiB). Validates integrity, schema version, and decompression-bomb checks before any mutation. Runs a **dry-run by default** (`confirm_apply=false`); pass `confirm_apply=true` to apply. Returns a `RestoreReport` with per-category `created/updated/skipped/failed` counts and `outcome` (`success`, `completed_with_failures`, `partial_failed_rolled_back`, `failed_rollback_incomplete`).  Admin-only when auth is enabled; the MCP service key is refused, since the restore writes ECM's own settings blob wholesale (bead 9kwzp.10).|
| `POST /api/backup/restore-dbas-saved` | Restore a saved DBAS artifact by filename (artifact must be in `/config/backups/`). Same dry-run/apply semantics as `/restore-dbas`. The saved file is not deleted.  Admin-only when auth is enabled. The MCP service key may run the counts-only preview and is refused the apply (`confirm_apply=true`), since applying writes ECM's own settings blob wholesale (bead 9kwzp.10).|
| `GET /api/backup/saved` | List saved DBAS backup artifacts under `/config/backups/`. Returns filename, size, and creation time. |
| `GET /api/backup/saved/{filename}` | Download a saved backup artifact (streamed). |
| `DELETE /api/backup/saved/{filename}` | Delete a saved backup artifact. |

**Dispatcharr backup first** (bead `enhancedchannelmanager-ppx8o`). An apply (`confirm_apply=true`) on `/restore-dbas` or `/restore-dbas-saved` first takes a Dispatcharr backup and waits for it, exactly as `POST /api/channels/bulk-commit` does above; a dry run takes none. On failure the route answers `409` with `detail.code` `dispatcharr_backup_failed` and `detail.override` `proceed_without_dispatcharr_backup`, and the restore does not start. Pass `proceed_without_dispatcharr_backup=true` (query parameter on `/restore-dbas`, body field on `/restore-dbas-saved`) to go ahead without one; that is journaled `backup_skipped`. The response carries `dispatcharr_backup` (`null` for a dry run).

### Dispatcharr backups (bead `enhancedchannelmanager-ppx8o`)

Dispatcharr's OWN backups (`/api/backups/`, Dispatcharr 0.15+), not ECM artifacts. ECM lists, takes and downloads them; it never restores, uploads or schedules one, and it deletes only the automatic backups it recorded taking, beyond its newest 5 (an internal retention step, not a route). All routes require a human administrator when authentication is enabled.

| Endpoint | Description |
|-|-|
| `GET /api/dispatcharr-backups` | `{support, settings, backups}`. `support` is `{supported, reason, dispatcharr_version, min_dispatcharr_version}`; when unsupported, `backups` is empty and Dispatcharr is not asked. Each backup is `{name, size, created, taken_by_ecm}`, where `taken_by_ecm` is `{kind: "automatic"\|"manual", trigger: "dbas_restore"\|"bulk_channel_edit"\|"manual"}` or `null`. `settings` is `{automatic_retention, bulk_channel_threshold, wait_seconds}`. MCP: allowed. |
| `POST /api/dispatcharr-backups` | Ask Dispatcharr to take a backup now. `202 {task_id, status: "pending"}`. Dispatcharr's task token is dropped and never returned. `409` with the reason before Dispatcharr 0.15; `502` (ECM's own wording, Dispatcharr's body is not relayed) when Dispatcharr refuses or is unreachable. Journaled `start`. MCP: allowed. |
| `GET /api/dispatcharr-backups/status/{task_id}` | `{task_id, state: "pending"\|"completed"\|"failed", filename, size_bytes, reason}`. Only for a task ECM started (`404` otherwise). A failure's `reason` is ECM's wording; Dispatcharr's error text is not relayed. MCP: allowed. |
| `GET /api/dispatcharr-backups/{filename}/download` | Streams the archive from Dispatcharr through ECM (`Content-Disposition: attachment`, `Cache-Control: no-store`). ECM authenticates to Dispatcharr with its own credential and never requests a download token; nothing is written to `/config`. `400` for a name that is not a backup file name, `404` for one Dispatcharr does not list, `409` before 0.15, `502` for an upstream refusal. Requires a signed-in human administrator even with authentication off once an operator account exists. **MCP: refused by name** in every mode (the archive holds provider credentials). Journaled `download` with the file name only. Exempt from the 30-second request timeout. |

#### Key restore parameters (`POST /api/backup/restore-dbas`)

| Parameter | Type | Default | Description |
|-|-|-|-|
| `file` | multipart file | required | The `.zip` backup artifact (plain or encrypted). |
| `confirm_apply` | bool | `false` | Set `true` to apply mutations. `false` (default) runs a counts-only dry-run; no changes are made. |
| `passphrase` | string | none | Required when the artifact is encrypted (detected from the file header). **Never logged or echoed.** |
| `selected_categories` | string (JSON array) | all categories | Comma-separated or JSON list of category keys to restore (e.g. `["m3u_accounts","channels"]`). Omit to restore all. |

#### RestoreReport response shape

```json
{
  "is_dry_run": true,
  "outcome": null,
  "categories": [
    {
      "entity_type": "m3u_account",
      "created": 0, "updated": 0, "skipped": 0, "failed": 0,
      "would_create": 3, "would_update": 0, "would_skip": 1,
      "skip_details": [
        { "reason": "already_exists_identical", "label": "My Provider", "source_export_id": 42 }
      ],
      "failure_details": []
    }
  ],
  "logo_misses": 0,
  "started_at": "2026-06-28T12:00:00Z",
  "completed_at": "2026-06-28T12:00:05Z",
  "notes": ["The restore was not confirmed, so it ran as a preview: nothing was changed, and the counts show what it would do."]
}
```

- `is_dry_run: true` → `would_*` counts are populated; `created/updated/skipped/failed` are zero.
- `is_dry_run: false` → `created/updated/skipped/failed` counts are populated.
- `outcome` is `null` on a dry-run (a plan has no realized outcome). On an apply: `success`, `completed_with_failures`, `partial_failed_rolled_back`, or `failed_rollback_incomplete`.
- `completed_with_failures` means the restore ran to completion and **nothing was rolled back**, but the result is not clean. Two independent triggers: at least one row in a non-fatal category failed (only `dispatcharr_users` is non-fatal; the failed rows are counted in their category's `failed` / `failure_details`), **or** an apply produced a replica **missing something the source had** — any of `channels_with_no_playable_stream`, `stream_urls_redacted`, `epg_links_unrestored`, `logo_misses`, `entities_blocked_by_dependency` or `custom_streams_unrestored` above zero (the last counts archived custom streams left off their channel because no custom stream here matched them, even when the channel keeps other streams; `custom_stream_unrestored_details` names each channel and stream, never an address; bead `enhancedchannelmanager-mkhk1`). Every row can succeed and every count read clean while the replica has lost its guide data, its branding, or the ability to play at all, which is exactly what a `success … failed 0` was measured describing. Either way the applied state stands. A **dry run** never downgrades: a preview that predicts a shortfall predicted it. The set and the reasoning for each inclusion and exclusion are in `docs/dbas_restore_contracts.md` → "The delivery-shortfall set".
- `failed_rollback_incomplete` means the run is **indeterminate**. Either a fatal failure occurred and the rollback could not fully undo it, **or** the run could not read the destination it describes — `destination_unreadable` is non-null — so its counts came from the "the destination is empty" fallback and describe the source. That second trigger overrides every other reading of the counts, and it is never `completed_with_failures`: nothing was lost, the cycle never read what it describes, so it is an error rather than a degraded warning.
- `logo_misses` is an aggregate count of logos that could not be matched or applied.

#### Error responses

| Status | Detail | When |
|-|-|-|
| 400 | `"Unsupported backup version"` | Artifact `schema_version` is newer than this ECM build supports. |
| 400 | `"Backup integrity check failed"` | A member's SHA-256 does not match the manifest. |
| 400 | `"Backup archive rejected"` | Decompression-bomb check failed (too many entries, too high a ratio, or excessive uncompressed size). |
| 400 | `"Not a valid ECM backup artifact"` | The artifact is missing `manifest.json`. |
| 400 | `"Could not decrypt artifact: wrong passphrase or corrupted artifact"` | Passphrase is wrong, or the encrypted artifact is corrupted. The same message is returned for both cases (no oracle). |

### Legacy ZIP/YAML endpoints

The full-backup ZIP holds ECM's own `settings.json`, `journal.db` and uploaded logos. The YAML export holds the sections you select, which can include M3U accounts, EPG sources, channel groups and profiles but never channels, Dispatcharr users or logos. Neither is a full Dispatcharr configuration round-trip. "Legacy" names the format, not its age. Current builds still write both: `GET /api/backup/create` and `POST /api/backup/save` produce the full-backup ZIP, and `GET /api/backup/export` the YAML. A full-backup ZIP restores on the build that wrote it from v0.18.2-0224 on, and on any later build. YAML restore applies no build-version check. The DBAS restore never applies `journal.db`, so it does not bring back ECM's rules and task schedules: restore those from a full-backup ZIP, which replaces them all, or from the matching YAML sections. The first-run restore wizard also uses these endpoints.

| Endpoint | Description |
|-|-|
| `GET /api/backup/create` | Download a legacy ZIP backup (`settings.json`, `journal.db`, and the `uploads/logos` directory). Its `journal.db` goes through the same allowlist scrub as a standard artifact, so it carries no ECM accounts, and its `settings.json` masks credential-class fields by name and scrubs credential-bearing URL values. The `tls` and `m3u_uploads` directories are **not** included (they hold private keys and playlists with credential-bearing stream URLs); restore still reads both so an artifact from an older build is reinstated in full. The archive is still not a redacted artifact: `settings.json` keeps `username`, and operator-authored free text travels verbatim. Treat the file as a secret. Returns 500 if the `journal.db` scrub cannot complete (see [Backup failure is fail-closed](#backup-failure-is-fail-closed)). |
| `POST /api/backup/restore` | Restore from an uploaded legacy ZIP backup. Returns `notices` (see [Restore notices](#restore-notices)). |
| `POST /api/backup/restore-initial` | Restore from a legacy backup during first-run setup. Serves an instance that has no user accounts yet, so no credentials are needed there; once the instance holds an operator identity it requires an authenticated human admin, exactly like `POST /api/backup/restore`. Returns `notices` (see [Restore notices](#restore-notices)). |
| `GET /api/backup/export-sections` | List available YAML export sections. |
| `GET /api/backup/export` | Export selected sections as a YAML file. Optional `?sections=` query parameter selects sections; omit for all. Redaction now runs through the same gather as the DBAS artifact, so this export is covered by the same three rules. |
| `POST /api/backup/validate` | Validate a YAML export file and return section item counts. |
| `POST /api/backup/restore-yaml` | Restore from a YAML export (selective-section restore). Strips the `***REDACTED***` sentinel rather than writing it into a destination credential column, and reports the affected fields for re-entry. If settings and Dispatcharr-backed sections are selected together, settings is restored first; a settings failure leaves local sections independent but reports every Dispatcharr-backed section failed without attempting it against the previous server. |
| `POST /api/backup/save` | Save a legacy ZIP backup to `/config/backups/`. |
| `POST /api/backup/restore-saved` | Restore from a saved legacy ZIP backup by filename. Returns `notices` (see [Restore notices](#restore-notices)). |

#### Restore notices

The three legacy-ZIP restore endpoints above (`/restore`, `/restore-initial`, `/restore-saved`) return an additive `notices: string[]` field alongside `restored_files`. It reports what the artifact could **not** carry, which `restored_files` structurally cannot: that list names what landed.

```json
{
  "status": "ok",
  "backup_version": "0.18.1",
  "backup_date": "2026-08-17T11:00:00Z",
  "restored_files": ["settings.json", "journal.db"],
  "notices": [
    "This instance has no ECM user account. A current backup does not carry ECM accounts: a Full Backup keeps only a fixed list of configuration tables, and a Configuration (DBAS) restore never applies journal.db, even from an encrypted backup with credentials included. Create your admin account through first-run setup. To move accounts to another instance, copy the whole /config directory instead."
  ]
}
```

Two notice types, both derived from the **live post-restore database** rather than predicted from the artifact, so a notice cannot claim a lockout that did not happen or miss one that did:

| Notice | Emitted when |
|-|-|
| First-run setup required | The instance holds no rows in `users` after the restore. Expected when restoring a standard artifact onto an instance that had no accounts. |
| Re-establish configured surfaces | A table in the re-establish set (`cloud_storage_targets`, `sync_targets`, `m3u_digest_settings`, `event_sync_exclusions`) had rows before the restore and none after. Row counts are compared on both sides of the file swap, so the notice names only what **this** instance lost. |

Other notices report an archive value the restore would not write as it stands. One of them, added in build 0.18.2-0261 (bead `enhancedchannelmanager-vbbhy`), is the saved-secret-cleared notice. The archive changes the SMTP host, the Emby, Plex or Jellyfin base URL, or the Dispatcharr URL, but carries no real value for that service's secret: the key is missing or holds the redaction placeholder. The restore clears the stored secret instead of keeping it for the new host, and the notice names the service, not a field. The address is compared as `POST /api/settings` compares it. An archived real secret is restored as usual, and an unchanged address keeps the stored secret with no notice. `POST /api/backup/restore-yaml` reports the same case as a `warnings` entry. A DBAS restore reports it as a report `notes` entry and a `credential_reentry_details` row. A DBAS restore never changes the Dispatcharr URL, so it only reports this for the SMTP host and the media server base URLs. No response shape changes. Since build 0.18.2-0270 (bead `enhancedchannelmanager-sx6mj`) an archive that keeps a non-empty SMTP host but turns SMTP encryption off (`smtp_use_tls` and `smtp_use_ssl` both false, as the settings model reads them, while the live settings have either on) counts the same way for the SMTP password: it is cleared unless the archive carries it, and the note says the backup turns off SMTP encryption. An archive that keeps the host but changes `smtp_port` (compared as the model reads it, so `"587"` is 587, and a port missing on either side is the default 587) clears it the same way, with a note naming the SMTP port.

Two more, added in build 0.18.2-0262 (bead `enhancedchannelmanager-1pqgo`), come from the outbound check `POST /api/settings` makes. Each archived Dispatcharr URL and Emby, Plex or Jellyfin base URL that differs from the stored one and is non-empty goes through the same check as the save (`_sanitize_base_url`: `http`/`https` only, scheme and authority only, then the mode-aware host policy with one DNS lookup, where a host that does not resolve is not a denial). The check runs under the `ssrf_outbound_mode` in effect after the restore. A refused URL is not written: the stored URL and that service's stored secrets are kept, a secret the archive carries for it is not taken, and the notice names the service and the reason, never the URL. An archived value that is not a string (a YAML `!!binary` scalar, a number, a list) is refused the same way, before the model could convert it. An accepted URL is stored as the save stores it. `ssrf_outbound_mode` itself may be tightened by a restore (`lan_friendly` to `public_only`) but never loosened; a less strict or unknown archived value keeps the stored mode, with a notice. `POST /api/backup/restore-yaml` reports both as `warnings` entries, and a DBAS restore as report `notes` entries (`would not be restored` on a dry run). A DBAS restore still never writes the Dispatcharr URL. No response shape changes.

`notices` is absent from a response served by a build predating it, and is an empty list in the ordinary case. Clients must tolerate both.

#### Restore failure

If one of the three legacy-ZIP restore endpoints fails after validation, it returns HTTP 500 with a fixed JSON `detail`. The detail says which state the instance is in; it never includes the exception text, which goes to the log scrubbed.

| `detail` begins with | Meaning |
|-|-|
| `The backup could not be restored. Nothing was changed` | The failure came before anything live was touched, or the restore was rolled back and the rollback was verified. The instance runs on its previous configuration. |
| `The backup could not be restored, and ECM could not confirm` | The rollback could not be verified, or the previous database would not reopen. Restart the container before retrying. |

Validation refusals (a bad archive, a missing manifest, an incompatible `journal.db`) still return 400 with their own detail.

Restoring a legacy ZIP no longer replaces the destination's own ECM accounts: `users`, `user_sessions`, `user_identities` and `password_reset_tokens` are snapshotted before `journal.db` is written and reinstated afterwards, including recreating a table the artifact did not ship. An instance that genuinely has no accounts reinstates nothing, which preserves the disaster-recovery path.

The `POST /api/backup/restore-dbas` and `/restore-dbas-saved` endpoints do **not** return `notices` and do not write `journal.db` at all: they restore the YAML categories and ECM's settings blob, so a DBAS restore never touches ECM accounts in either direction.

#### Backup failure is fail-closed

Both backup producers reduce their copy of `journal.db` to an allowlist of tables and redact the surviving cells before any bytes enter the archive. Every failure path in that scrub aborts the backup:

| Path | Behaviour on scrub failure |
|-|-|
| `GET /api/backup/create` | `500` with `"Failed to create backup: ..."`. No ZIP is returned. |
| `dbas_backup` task (`POST /api/backup/restore-dbas` consumes its output) | The task run fails and no artifact or `.sha256` sidecar is written. |

An unopenable database, an unreadable or un-rewritable table, and a `journal.db` that is not a SQLite database at all are all failures rather than fallbacks. Earlier builds fell back to shipping the raw database behind a `200`. A `500` here is the control working, not a broken backup subsystem; the unscrubbed temporary copy is destroyed on the way out.

A row in `alert_methods` whose `config` does not parse as a JSON object loses its whole `config` value to the literal `***REDACTED***` sentinel rather than shipping unparsed. On restore, that sentinel normally preserves the destination's config instead of being stored literally. ntfy is intentionally excluded from this whole-config restoration: the sentinel remains unresolved, and the operator must re-enter the ntfy configuration. This whole-blob case is distinct from a parsed ntfy JSON config in a standard backup, where the topic and token are redacted. An authenticated target requires both values to be re-entered. A local topic may be retained only for an unauthenticated same-instance destination when the row ID, method type, and normalized server URL all match and the local row has no token. An encrypted backup with credentials included preserves the ntfy config.

### Cloud destination endpoints

| Endpoint | Description |
|-|-|
| `GET /api/cloud-targets` | List configured cloud storage targets (credentials masked). Admin-only when auth is enabled; the MCP service key is admitted, since every credential in the response is masked (bead 9kwzp.10). |
| `POST /api/cloud-targets` | Create a cloud storage target. A credential set missing a key the provider requires is refused with `422` (see `PATCH`). Admin-only when auth is enabled. The MCP service key is refused with `403`: the route is on `MCP_REFUSED_TOOL_ROUTES` (bead 04c0u.4), because a write repoints scheduled credential-bearing uploads and sets the `insecure` TLS-verification flag (bead 9kwzp.10). See **Not over MCP** below. |
| `GET /api/cloud-targets/{id}` | Get a cloud storage target. |
| `PATCH /api/cloud-targets/{id}` | Update a cloud storage target. `credentials`, when sent, replaces the whole stored set and must be complete for the provider: a set missing a required key (S3 `bucket_name`, `access_key_id`, `secret_access_key`; Google Drive `service_account_json`, `folder_id`; WebDAV `base_url`; OneDrive `client_id`, `client_secret`, `tenant_id`, `drive_id`) is refused with `422` naming the missing keys (`drive_id` as `Drive ID (drive_id)`), and so is a `provider_type` change without a new `credentials` set. Omit `credentials` to keep the stored set. Admin-only when auth is enabled. The MCP service key is refused with `403`, as for `POST`. |
| `DELETE /api/cloud-targets/{id}` | Delete a cloud storage target. Answers `200` with `{"journalRowsUnwritten": n}` (it was `204` before bead hjtln.7). Admin-only when auth is enabled. The MCP service key is refused with `403`, as for `POST`. |
| `POST /api/cloud-targets/{id}/test` | Test connectivity to a saved cloud storage target, using its stored credentials. Admin-only when auth is enabled; the MCP service key is refused (bead 9kwzp.6). Also requires an authenticated human admin while `require_auth` is false, on any instance that already holds an operator identity (bead 2u4e0). |
| `POST /api/cloud-targets/test` | Test connectivity with inline (not-yet-saved) credentials. Same gate as `/{id}/test`. A `onedrive` set missing a required key, `drive_id` included, is refused with the same `422` as a save. |

**Supported provider types:** `s3` (AWS S3, MinIO, Backblaze B2), `gdrive` (Google Drive), `webdav`, `onedrive` (OneDrive and SharePoint, through Microsoft Graph), and `dropbox` (bead nponj). No provider type is deferred. A provider type that a release defers produces a per-target failure on each backup run, and its test answers "not supported".

**Dropbox credentials.** `refresh_token` with `app_key`, plus `app_secret` unless the refresh token came from the PKCE flow; or a legacy long-lived `access_token`. A set with neither token is refused with `422` naming `refresh_token`, and a `refresh_token` without `app_key` is refused with `422` naming `app_key`. When both tokens are present the refresh token is used.

See the [user guide](user_guide/backup-restore/configure-cloud-destinations.md) for per-provider credential fields.

**Not over MCP** (beads `enhancedchannelmanager-04c0u.4`, `enhancedchannelmanager-vphun`). `POST`, `PATCH` and `DELETE /api/cloud-targets[/{id}]` are on `MCP_REFUSED_TOOL_ROUTES`, so the MCP key always gets `403`. The MCP `create_cloud_target`, `update_cloud_target` and `delete_cloud_target` tools say so, name the target, say nothing was changed and point to Settings > Backup & Restore > Cloud Storage Targets; the `delete_cloud_target` preview says the confirmed delete will be refused. `list_cloud_targets` works, and its reads are masked.

**A read echoed back is refused** (bead `enhancedchannelmanager-2vnvb`). `GET /api/cloud-targets` masks every credential value as `"***"` plus its last four characters (`"***"` alone for eight characters or fewer), and returns `"credentials": {"error": "Could not decrypt"}` for a target whose stored credentials cannot be decrypted. On `POST /api/cloud-targets` and `PATCH /api/cloud-targets/{id}`, a `credentials` object whose `error` key holds `"Could not decrypt"`, or with any value at any depth that is `"***REDACTED***"` or exactly `"***"` followed by at most four characters, is refused with `400` naming the fields and never the values, before the completeness check; nothing is written. Before build 0.18.2-0275 a read of a complete set sent back was stored, replacing the real secrets with their masks. Leave `credentials` out to keep the stored set. The check is the one sync targets use (`credential_echo.refuse_credential_echo`).

### Sync target update (`PUT /api/sync-targets/{id}`)

A partial update: an omitted field keeps its stored value, so `credentials` and `schedules_direct_password` can be left out to keep the stored secrets. `credentials`, when sent, replaces the stored set whole; `schedules_direct_password` replaces the stored one, and `""` removes it.

**Not over MCP** (bead `enhancedchannelmanager-so7fl`). `POST`, `PUT` and `DELETE /api/sync-targets[/{id}]` are on `MCP_REFUSED_TOOL_ROUTES`, so the MCP key always gets `403`. The MCP `create_sync_target`, `update_sync_target` and `delete_sync_target` tools say so, name the target, say nothing was changed and point to Settings > Backup & Restore > Cross-Instance Sync; the `delete_sync_target` preview says the confirmed delete will be refused. The rules below describe the route for an admin session.

**Masked values are refused** (bead ev1y8). Every read masks a credential value as `"***"` plus its last four characters (`"***"` alone for eight characters or fewer). A `credentials` value, at any depth, that is exactly `"***"` followed by at most four characters is refused with `400` on `POST /api/sync-targets` and on this route, whether or not `base_url` changes, naming the fields (`"credentials.username, credentials.password hold the masked value ECM returns ..."`) and never the values; nothing is written. A client that reads a target and writes it back must leave `credentials` out or send the real values. A real value that starts with `"***"` and is longer than seven characters is accepted.

**The unreadable read shape and the redaction placeholder are refused too** (bead `enhancedchannelmanager-5zt83`). When the stored credentials cannot be decrypted (the encryption key changed), every read returns `"credentials": {"error": "Could not decrypt"}`. A `credentials` object whose `error` key holds `"Could not decrypt"` is refused with `400` on create and update, and so is any value, at any depth, equal to `"***REDACTED***"`; nothing is written, so the stored ciphertext stays as it was. Send real credentials to replace unreadable ones. These checks and the masked-value check are one (`credential_echo.refuse_credential_echo`, called by `routers.sync_targets._refuse_masked_credentials`), shared with cloud targets since build 0.18.2-0275.

**No query or fragment** (bead ev1y8). A new `base_url` containing `?` or `#` is refused with `400` on create and update, because the sync client appends the API path to it. A stored value that already has one is left alone, and resending it unchanged still saves.

**No backslash** (bead `enhancedchannelmanager-er5p5`). A new `base_url` containing `\` anywhere is refused with `400` on create and update (`"base_url cannot contain a backslash (\): a browser reads it as / and would show a different host than the one ECM connects to. Use / instead."`), and nothing is written. `https://evil.example\@b.example.com` is host `b.example.com` to ECM's URL parser and to httpx, which is what the outbound address policy checks and what sync connects to, but host `evil.example` to a browser. A target stored with a backslash before build 0.18.2-0274 keeps reading and syncing as before (the check and the connection read the same host), and resending it unchanged still saves; changing it to another URL with a backslash is refused.
The query, fragment, backslash and userinfo rules are one check (`routers.sync_targets._refuse_new_base_url_shape`); on update the secret-destination check runs first, so a move without the secrets still names them.

**No user name or password in `base_url`** (bead `enhancedchannelmanager-g1aw4`). Every read shape (`GET /api/sync-targets`, `GET /api/sync-targets/{id}`, and the create and update responses) replaces the userinfo of `base_url` (`user:pass@` before the host) with `***REDACTED***` and keeps the scheme, host, port and path; the MCP `list_sync_targets` tool and the `delete_sync_target` preview print it the same way. A new `base_url` with userinfo is refused with `400` on create and update (`"base_url cannot contain a user name or password (user:pass@ before the host): send them in credentials instead."`), and nothing is written; on update the secret-destination check runs first, so a move without the secrets still names them. A target stored with userinfo before build 0.18.2-0270 keeps working: sending back the redacted `base_url` it was read with is read as the stored URL (unchanged, no secrets needed), and resending the stored URL verbatim is unchanged too.

**A new `base_url` needs the secrets in the same request** (bead ev1y8, the rule `POST /api/settings` applies since bead ivxuv). Otherwise the next sync would send the stored secrets to the new host. When `base_url` moves and the target stores replica credentials, the request must send `credentials`. When it also stores a Schedules Direct password, the request must send `schedules_direct_password` (`""` removes it, which also satisfies the rule). Otherwise the answer is `400` naming each missing secret, joined with `; `, for example `"The sync target's username and password are required when changing its base URL: send credentials with the new base_url"`, and nothing is written, including the request's other fields. The credentials are named "username and password" when the stored set has a `username` or `password` key, "API key" when it has `api_key`, and "replica credentials" otherwise, including stored credentials that cannot be decrypted, which count as stored. `credentials: {}` satisfies the rule: it replaces the stored set with none, so nothing stored is sent and the next sync fails to sign in. If the stored secrets change between the check and the write (another request stores one for the old address), the update answers `409` and writes nothing; reload and retry. `base_url` is compared by `routers.settings.destination_changed`, the function `POST /api/settings` uses, but with the path included: a sync target sends every request to `base_url` plus the API path, so behind a path-routed proxy the path selects the instance. A different scheme, path (letter case included), host, port or userinfo is a move; trailing slashes and the letter case of the scheme and host (not an IPv6 zone) are not. Resending the stored `base_url`, or editing other fields, needs no secret, and neither does a target with none stored. The MCP `update_sync_target` tool takes an optional `schedules_direct_password` for this (bead ispab), though ECM refuses the tool's request to the MCP key (see above).

## Authentication

| Endpoint | Description |
|-|-|
| `GET /api/auth/status` | Get authentication status and configuration |
| `GET /api/auth/setup-required` | Check if first-run setup is needed |
| `POST /api/auth/setup` | Complete first-run setup (create admin account) |
| `POST /api/auth/login` | Login with username/password |
| `POST /api/auth/logout` | Logout and clear session |
| `POST /api/auth/refresh` | Refresh access token. Rotates the refresh token on every accepted call. The **immediately-prior** refresh token stays acceptable until its successor is actually used (rotation confirmation, bead `upkp1`): presenting it returns a fresh access-token cookie and NO refresh cookie, never rotates, and never extends the session's `expires_at`. Exactly one generation is retained, so a token two rotations old is refused. Refusals return 401 and are logged with a reason code. |
| `GET /api/auth/me` | Get current user info |
| `PUT /api/auth/me` | Update current user profile |
| `POST /api/auth/change-password` | Change current user's password |
| `POST /api/auth/forgot-password` | Request a password reset email. Always returns the same success response for known and unknown addresses. Limited to 5 requests/minute per client; one unused link is retained per local account and repeat email for that account is suppressed for 5 minutes. The link's origin comes from the `public_base_url` setting when it is set; otherwise it falls back to the caller-supplied `X-Forwarded-Host` / `Host` headers, which is why the setting exists (beads qsqfv, 04c0u.2). Only an `http` or `https` link with a host is emailed: any other scheme sends no email, with the same response. The link is HTML-escaped in the HTML part (bead aveo9). |
| `POST /api/auth/reset-password` | Reset a password with a one-hour, single-use token. Limited to 10 requests/minute per client and 10 password-validation attempts per token. Success revokes the account's existing sessions (bead 04c0u.2). |
| `GET /api/auth/providers` | List available auth providers |
| `POST /api/auth/dispatcharr/login` | Login via Dispatcharr credentials. After the token request accepts the password, ECM reads `GET /api/accounts/users/me/` to learn which Dispatcharr user it is, and finds the local account by that user's id. If that lookup is refused, times out, cannot connect, answers anything but `200`, or answers without a user `id` and `username`, the login fails (`503`, or `401` when Dispatcharr refuses the token it issued) and no account or session is created (bead `enhancedchannelmanager-mzsi9`; it used to fall back to the typed username as the account id). `POST /api/auth/identities/link` with `provider: "dispatcharr"` follows the same rule. |
| `GET /api/auth/identities` | List linked auth identities for current user |
| `POST /api/auth/identities/link` | Link a new auth identity to current user |
| `DELETE /api/auth/identities/{id}` | Unlink an auth identity |
| `GET /api/auth/admin/settings` | Get auth settings (admin) |
| `PUT /api/auth/admin/settings` | Update auth settings (admin). Only provided fields change. Turning `require_auth` from `true` to `false` also needs `"confirm": "DISABLE AUTHENTICATION"` in the same body, matched exactly (case-sensitive, no surrounding spaces); without it the request returns `400` with `detail.code: "confirmation_required"` and `detail.required_confirmation`, and nothing in the request is saved. Other fields, re-enabling auth, and saves while auth is already off need no confirmation (bead 04c0u.12.1). |
| `GET /api/auth/admin/users` | List users (admin) |
| `GET /api/auth/admin/users/{id}` | Get user details (admin) |
| `PUT /api/auth/admin/users/{id}` | Update user (admin) |
| `DELETE /api/auth/admin/users/{id}` | Delete user (admin) |

## User Management (Admin)

| Endpoint | Description |
|-|-|
| `GET /api/admin/users` | List all users (paginated, searchable) |
| `POST /api/admin/users` | Create new user |
| `GET /api/admin/users/{id}` | Get user details |
| `PATCH /api/admin/users/{id}` | Update user |
| `DELETE /api/admin/users/{id}` | Delete (deactivate) user |

## Health

| Endpoint | Description |
|-|-|
| `GET /api/health` | Liveness check (public, no subsystem probing). Returns `status`, `service`, `version`, `release_channel` and `git_commit` only. |
| `GET /api/health/container` | Container diagnostics for the Dashboard's ECM service card. **Authenticated** (any signed-in user, admin not required; deliberately not in `AUTH_EXEMPT_PATHS`, because `memory` or `layer` marks instances that reset to first-run on restart). Returns two classifications and nothing else, never a path, mount source, filesystem type or environment value: `config_storage` is `volume` (disk-backed mount, data persists), `memory` (`tmpfs` or `ramfs`, data is lost on restart), `layer` (no mount, data is lost when the container is recreated) or `unknown` (the mount table could not be read, or the diagnostic failed); `interpreter` is `image_venv` (running in the image's `/opt/venv`), `other` or `unknown` (the diagnostic failed). Computed from `/proc/self/mountinfo` and `sys.prefix` once per process, with the same rules as the entrypoint's `config_dir_storage`. |
| `GET /api/debug/request-rates` | Request rate statistics (diagnostics) |
