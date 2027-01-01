# Dispatcharr API Reference

## Schema / OpenAPI

> **Corrected 2026-08-03** (bead `enhancedchannelmanager-r9oqx`, PR #765 team review). This section previously said the schema endpoint was `/swagger.json`, "returns YAML despite the name." That was wrong for Dispatcharr 0.28.2 and the staleness sat behind three shipped bugs (`enhancedchannelmanager-q6xjl`, `-lsa0s`, and the dry-run parity fix in `-y6zg6`) before anyone re-checked it against a live instance.

Dispatcharr 0.28.2 serves its API schema via **drf-spectacular** at:

- **Schema endpoint:** `GET /api/schema/`
- **Format:** **YAML by default** (`content-type: application/vnd.oai.openapi`). A bare `GET` returns a YAML document, not JSON — `response.json()` raises `Expecting value: line 1 column 1 (char 0)` on it.
- **To get JSON:** pass `?format=json`. ECM must always request `GET /api/schema/?format=json` — this is fix B of bead `q6xjl`.
- **Swagger UI:** `http://<dispatcharr-host>:9191/api/swagger/` (unaffected — this is the rendered UI, not the schema document itself).

To fetch programmatically from within ECM (see `backend/dispatcharr_client.py::get_user_schema_write_fields` for the live implementation):
```python
response = await client._request("GET", "/api/schema/", params={"format": "json"})
response.raise_for_status()
doc = response.json()
paths = doc.get("paths", {})
```

There is no `/swagger.json` route on 0.28.2 and no YAML-despite-the-name behavior on `/api/schema/` — the renderer is exactly what its content-type says, and the fix is the query parameter, not a different parser.

### How to verify a path against the live schema

Three of ECM's Dispatcharr integration bugs (`q6xjl`, `lsa0s`, and the settings-agents importer's original guesses) trace back to a path being asserted from memory or a stale doc instead of checked against the running instance. Before adding or trusting a claim about a Dispatcharr endpoint:

1. Fetch the live schema: `GET /api/schema/?format=json` (see above — do not fetch the bare route).
2. Check the `paths` object in the response for the exact path you intend to call, and inspect its `get`/`post`/`patch`/`delete` keys for the request/response shape.
3. If you cannot reach a live instance, use the recorded fixtures below. Most are literal slices of a real 0.28.2 response; fixtures captured from another version or shape-preserving redactions say so in their metadata:
   - `backend/tests/fixtures/dispatcharr_openapi_recorded.json` — a slice of the `/api/schema/?format=json` document (the `/api/core/settings/` and `/api/core/settings/{id}/` path items, plus the `User` component schema). Re-recorded from **0.35.1**; see [Dispatcharr 0.35 support](#dispatcharr-035-support).
   - `backend/tests/fixtures/dispatcharr_core_settings_recorded.json` — the shape of `GET /api/core/settings/` (a bare list, non-contiguous integer ids).
   - `backend/tests/fixtures/dispatcharr_dvr_recurring_rules_recorded.json` — the shape of `GET /api/channels/recurring-rules/` and the dead-endpoint capture for the old `/api/dvr/rules/` guess.
   - `backend/tests/fixtures/dispatcharr_recordings_recorded.json` — `GET`/`POST`/`DELETE` on `/api/channels/recordings/`, captured on **0.29.0** (the others are 0.28.2). The only fixture here with populated rows *and* a refused request: it records the `400 "End time must be in the future."` a past-dated create earns, and the destination writing its own key into `custom_properties` between the 201 and the next GET.
   - `backend/tests/fixtures/dispatcharr_epg_grid_recorded.json` — the `{"data": [...]}` response shape from `GET /api/epg/grid/`, captured on **0.29.0** with one synthetic program and then value-redacted without changing fields or scalar types.
   - `backend/tests/fixtures/dispatcharr_v019_shapes_recorded.json` — the request/response shapes the v0.19.0 Dispatcharr features build on, recorded live on **0.35.1** (by digest) from the throwaway harness with synthetic data (bead `h7xxj.3`): `is_radio` / `override.is_radio` / `effective_is_radio` on streams and channels and the `is_radio` (streams) versus `only_radio` (channels, effective value) filters; group `is_custom` / `sort_order` / `min_channel_number`, `claim-custom` / `unclaim-custom`, and `groups/reorder/` (204, full replace, empty list resets); channel profile `start_empty`; M3U account `hash_key` (normalized, 400 on an unknown field, 409 while the rehash refresh runs); `auto-created-channels-count` measured against a real account delete; EPG grid `days` / `prev_days` / `start` / `end` / `channel_profile_id`; `refresh-account-info` (202, then fields on the M3U profile, provider credentials included); backups list, create and status (`task_token` redacted, no download token requested). Channel `hidden_from_output` and the `visibility_filter` list parameter (bead `7kawe`). Each section says `provenance: live` or `source-derived`; only the proxy `next_stream` / `change_stream` **success** bodies are source-derived, because a success needs a channel streaming real media. Re-record from the harness in `tests/dbas-test-env/` (pinned to the same digest; see its README) and keep `backend/tests/unit/test_h7xxj3_harness_pin_and_v019_fixtures.py` green.
   - `backend/tests/fixtures/dispatcharr_openapi_paths_manifest.json` — **every** path and method the live **0.35.1** document exposes (all 253), with bodies stripped. It was first recorded from 0.28.2 (224 paths). Use it to answer "does this path exist, and does it allow this method?" without a live instance; use the fixtures above when you need the *shape* of a response.
4. A path that "sounds right" by analogy to another resource is a guess, not a fact — Dispatcharr's namespacing is not fully consistent (see the DVR rules case below), and a wrong guess here has shipped a JSON-parse failure, a 404 on every apply, and a silently-empty backup category.

### The automated sweep (ADR-014)

You do not have to remember step 4. `backend/tests/unit/test_dispatcharr_client_contract_sweep.py` runs in the normal pytest gate and checks **every** `(method, URL template)` in `backend/dispatcharr_client.py` — derived from the source with an `ast` walk, never a hand-maintained list — against the recorded paths manifest above. It asserts path existence, allowed method, and path-parameter count/type; request and response **body shape are out of scope** (that is what the deep fixtures in step 3 are for). See [ADR-014](adr/ADR-014-dispatcharr-api-drift-strategy.md) for why the two mechanisms are complements, not substitutes.

**Re-recording the manifest.** Deliberate, not scheduled — when adopting a new Dispatcharr version, or when a PR adds client methods the manifest predates:

```bash
# Capture the raw document (read-only GET; ?format=json is required)
curl -s 'http://<dispatcharr-host>:9191/api/schema/?format=json' \
    -H 'X-API-Key: <key>' > /tmp/disp_schema.json
# Read the version the same way ECM's advisory does
curl -s 'http://<dispatcharr-host>:9191/api/core/version/' -H 'X-API-Key: <key>'

python scripts/record_dispatcharr_openapi_manifest.py \
    --schema /tmp/disp_schema.json --dispatcharr-version 0.35.1 \
    --image 'ghcr.io/dispatcharr/dispatcharr@sha256:<digest>' \
    --version-response '{"version":"0.35.1","timestamp":null}'
```

`--image` must name the image by digest (resolve a tag with `docker buildx imagetools inspect`), and `--version-response` is the literal `/api/core/version/` body; the script refuses a floating tag or a version reply that disagrees with `--dispatcharr-version`. Record from a disposable instance seeded with synthetic data, never from a production Dispatcharr. The script performs no network request of its own, so CI stays hermetic. Read the resulting fixture diff — it is a readable summary of what moved upstream. If you also intend to *support* the new version, update `TESTED_DISPATCHARR_SERIES` in `backend/dispatcharr_client.py` in the same change, or the connection test will keep warning operators that it is untested. `test_manifest_version_is_a_tested_series` fails if the manifest's series is missing from that constant.

## Dispatcharr 0.35 support

**Measured, not assumed.** Bead `enhancedchannelmanager-pge24`, 2026-12-25, against a disposable Dispatcharr container seeded with synthetic data only (a 4-stream M3U and a 2-channel XMLTV served from a sibling container). Image `ghcr.io/dispatcharr/dispatcharr:0.35.1` (the tag has no `v` prefix), index digest `sha256:0885574e929b77e7b7d2f5ab9715b0b731dc84757411a9543aeb6acef35673f5`; `GET /api/core/version/` returned `{"version":"0.35.1","timestamp":null}`. This proves ECM's code paths against synthetic data, not real-provider behaviour.

`TESTED_DISPATCHARR_SERIES` is `("0.28", "0.35")`. The 0.29 to 0.34 series are not listed: no capture was taken from them, so ECM still shows its version notice for them.

What changed between 0.28.2 and 0.35.1, and what ECM did about it:

- **Paths manifest.** 224 → 253 paths. 29 paths were added (plugin, log, app-data and HLS-session routes, `claim-custom`/`unclaim-custom` on channel groups, image routes); none were removed, and no method or path-parameter type changed on a path ECM calls. The contract sweep passes unchanged.
- **`dispatcharr_openapi_recorded.json`** re-recorded. In the retained subtrees, only `User.email` moved: it is now a `oneOf` that also admits an empty string. ECM reads only property names and `readOnly` from that schema, so the users importer is unaffected.
- **Checked and unchanged**, not re-recorded:
  - `dispatcharr_core_settings_recorded.json`: still a bare list of `{id, key, name, value}` rows with non-contiguous ids. 0.35.1 adds one key, `reverse_proxy_auth`. It is an authentication setting, so it is never synced across instances: `tasks/dbas_sync_engine.py` names it in `NEVER_SYNC_CORE_SETTINGS_BLOBS`, which is subtracted before the sync allowlist and any per-target opt-out are read (bead `enhancedchannelmanager-saalv`). An archive restore does not apply it either: the settings importer's credential and auth denylist (`DANGEROUS_SETTING_KEY_MARKERS`, marker `auth`) skips it and reports it by name. `backend/tests/tasks/test_saalv_reverse_proxy_auth_never_synced.py` guards both.
  - `dispatcharr_dvr_recurring_rules_recorded.json`: the openapi slice, the bare `[]` list and the comskip body are identical; `/api/dvr/rules/` still falls through to the SPA shell (`200 text/html`).
  - `dispatcharr_recordings_recorded.json`: the openapi methods and the `Recording` component are identical. A live create, list and delete returned the same keys, and a past-dated create still returns `400 {"non_field_errors": ["End time must be in the future."]}`.
  - `dispatcharr_epg_grid_recorded.json`: a real programme row has the same keys and types (integer `id`, `Z`-suffixed timestamps). Rows Dispatcharr generates for channels without EPG carry a string `id` (`dummy-standard-<channel>-<time>`), `+00:00` timestamps and a `custom_properties` key; 0.29.0 already generated those.
- **The locked `custom` M3U account** now carries channel-group rows. See [The locked `custom` M3U account](#the-locked-custom-m3u-account).

### The locked `custom` M3U account

**Measured, not assumed.** Bead `enhancedchannelmanager-dfg1k`, on the same 0.35.1 instance; recorded in `backend/tests/fixtures/dispatcharr_locked_custom_account_recorded.json`.

Dispatcharr seeds one M3U account named `custom` with `locked: true`. It existed on 0.28.2 too, and custom streams (a stream saved without an account) have always been attached to it. `GET /api/m3u/accounts/` returns it next to the real providers, and on a fresh install it is **id 1**, the lowest.

What 0.33 changed: `ChannelGroup.objects.mark_custom` gives the locked account a `channel_groups` row for every group created through `POST /api/channels/groups/`, for every group a channel that is not `auto_created` is saved into (a `post_save` signal on `Channel`), and through the new `POST /api/channels/groups/{id}/claim-custom/`. ECM never sends `auto_created: true` when it creates a channel (and the clear-flags action sends `false`), so **every group ECM puts a channel into gains a row on the locked account**. Dispatcharr's own serializers leave these rows out (`provider_m3u_accounts()` excludes `locked`), and use them only for `is_custom` and to keep provider cleanup from deleting the group.

Writes to the locked account, measured:

| Request | Status |
|-|-|
| `PATCH`, `PUT` or `DELETE /api/m3u/accounts/{id}/` | `400 {"error": "Cannot modify or delete a locked M3U account"}` |
| `PATCH /api/m3u/accounts/{id}/group-settings/` | `200`, the write is stored |
| `POST /api/m3u/refresh/{id}/` | `202`; the account then shows `status: error`, "No M3U source available (missing URL and file)" |

What that did to ECM before this change, confirmed by running ECM's own `DispatcharrClient` against the instance:

- `get_all_m3u_group_settings` collapses rows per group with "auto-sync on first, then a row with a profile selection, then the lowest `m3u_account_id`". A group with a provider row and a locked row, both with auto-sync off, collapsed to the **locked** row, so ECM read that group's settings from a row no provider uses. Groups that only the locked account touched appeared as M3U-associated groups.
- Orphan detection (`GET /api/channel-groups/orphaned`) treats any group with a group-settings row as provider-associated, so an empty user-created group, or a provider group that once held a user channel, was never reported.
- Selection convergence (`normalize_group_selections`) and the enforced-global cascade wrote `channel_profile_ids` into the locked account's rows, and Dispatcharr accepted them.

ECM now treats the account as not a provider. `backend/m3u_locked_account.py` holds the predicate (`locked is True`; the name is not consulted). Locked accounts are left out of `get_all_m3u_group_settings`, `get_m3u_group_settings_by_provider`, selection convergence, the sibling cascade, and the legacy YAML restore (which would otherwise try to delete it and then create a second, unlocked `custom` account). A group-settings save or auto-sync toggle aimed at it is refused with `400`. M3U refresh and the change monitor already skipped it by name.

Left as they are, on purpose: the lists that only map an account id to a name or a connection cap (stream prober, bandwidth, stats, digests), because custom streams really belong to this account. Also unchanged: the shared-group check when an M3U account is deleted, which still counts locked rows. A locked row there means the group holds a user channel, and Dispatcharr protects such groups from provider cleanup for the same reason. The DBAS M3U importer matches the archived `custom` account to the destination's own by name and skips the create, which is already correct.

### ECM's Dispatcharr login must be an admin

Dispatcharr drops fields from its answers to a user below admin (`user_level` 10). Checked live on 0.35.1 with an admin and a level-1 user side by side, and in the upstream serializers per release:

| Resource | Field left out for a non-admin | Since |
|-|-|-|
| `GET /api/m3u/accounts/` | `password` | 0.28 (every supported release) |
| `GET /api/channels/streams/` | `url` | 0.33 |
| `GET /api/m3u/accounts/` | `server_url`, `username` | 0.35 |
| `GET /api/epg/sources/` | `url`, `username`, `custom_properties`; `last_message` is replaced by a fixed string | 0.35 |

The requests still return `200`; the fields are absent, not empty. Probing, backups and restores would then run on incomplete data without an error, so ECM's connection must use an admin user's API key or login. The operator-facing version is in `docs/user_guide/getting-started/connect-dispatcharr.md`.

The M3U `password` row was earlier listed as 0.32. The upstream source says otherwise: `M3UAccountSerializer.to_representation` has re-added the write-only `password` for admins only since v0.28.0 (upstream commit `66089f14`), and no serializer changed for non-admins between v0.31.0 and v0.32.0.

The connection test reads the user's `user_level` from `GET /api/accounts/users/me/` (any authenticated user may call it) and returns a non-blocking `user_level_warning` when it is below 10 (bead `enhancedchannelmanager-lkckr`). The text is built by `dispatcharr_login_level_warning` in `backend/dispatcharr_client.py` from the version `/api/core/version/` reports, following this table. A version newer than 0.35 gets the 0.35 list. When the version cannot be read, it lists everything and says the list depends on the version. A body without an integer `user_level` produces no notice. In API key mode the level comes from the request that verified the key; in password mode it is one extra request with the token the login issued, never a second login. The body also carries the user's `api_key`, so nothing from it is logged except the level.

## Concurrency: 0.28.x offers no conditional update

**Measured, not assumed.** Bead `enhancedchannelmanager-auocn`, 2026-08-15, against a live Dispatcharr 0.28.2 instance. `GET /api/schema/?format=json` returned `200` and roughly 716 KB of JSON. Searched in full, that document contains:

| Looked for | Occurrences |
|-|-|
| `If-Match` | 0 |
| `If-None-Match` | 0 |
| `If-Unmodified-Since` | 0 |
| `ETag` | 0 |
| `412` (as a declared response) | 0 |

Further, `PATCH /api/channels/channels/{id}/` declares the path `id` parameter and nothing else, and the `Channel` and `PatchedChannel` component schemas carry **no** version, revision or modified-at field. So there is not even a token to compare client-side and reject on: the absence is at every layer, not just the HTTP one.

**What this constrains.** Any ECM write that reads a Dispatcharr row, decides something from it, and then writes it back is a read-modify-write with no compare-and-set available. It cannot be made atomic against a concurrent writer, and no amount of client-side care changes that. The mitigations actually available are:

1. **Re-read immediately before the write** and skip when the row has already moved. This narrows the window to one round trip; it does not close it. `backend/channel_group_reparent.py::_still_belongs_to_group` is the worked example, and its docstring says "check, not atomicity" for exactly this reason.
2. **Withhold the write only on positive evidence.** A re-read that fails, or returns a shape without the field being checked, must proceed. Refusing on no evidence converts a rare lost update into a common outright failure.
3. **Report what actually happened**, so a skipped write is a logged, counted outcome rather than a silent one.

**Before proposing optimistic concurrency for a Dispatcharr write, re-run the measurement above against the version you are targeting.** This finding is pinned to 0.28.x, and was re-measured on **0.35.1** (bead `enhancedchannelmanager-pge24`): its schema still contains no `If-Match`, `If-None-Match`, `If-Unmodified-Since`, `ETag` or `412`, and neither `Channel` nor `PatchedChannel` has a version, modified or updated field. If a later release adds `ETag` or a `modified_at` field, this section is what should change, and the re-record procedure in [The automated sweep (ADR-014)](#the-automated-sweep-adr-014) already captures the schema you would check it in.

## Channel streams ordering

A channel's `streams` list is ordered, and the order is part of what a write sets.
Read from Dispatcharr's public source at tag `v0.34.1` (commit
`7448c4ad4e39256c3a810db12fc674ee52147617`) and on `main`, 2026-11-27:

- `apps/channels/models.py`: `Channel.streams` is a `ManyToManyField(Stream,
  through="ChannelStream")`. `ChannelStream` has `order =
  models.PositiveIntegerField(default=0)`, `Meta.ordering = ["order"]` and a
  `UniqueConstraint` on `("channel", "stream")`, so a stream appears on a channel
  at most once.
- `apps/channels/serializers.py`: reads build `streams` from
  `obj.channelstream_set.all()`, which follows that ordering. Writes assign
  `order` from each id's position in the submitted list (`enumerate`) on create
  and on update; an update without `streams` leaves the order alone.

Not verified: the channel viewset's prefetch, which the serializer comments say
also orders by `order`. ECM already depends on this ordering:
`backend/routers/channels.py::reorder_channel_streams` and the MCP
`reorder_streams` tool (`mcp-server/tools/channels.py`) set priority purely by
list position. The DBAS channel importer compares the ordered list before
rewriting a channel's attachment. A live round-trip check is listed under
pending acceptance in `docs/testing/p3_sync_reporting.md`.

## Hidden channels (`hidden_from_output`, `visibility_filter`)

Dispatcharr 0.25 added `Channel.hidden_from_output` (absent in 0.24). Read from
the 0.35.1 source (`apps/channels/models.py`, `apps/channels/api_views.py:1522`)
and recorded live on 0.35.1 in the `channel_hidden_from_output` shape of
`backend/tests/fixtures/dispatcharr_v019_shapes_recorded.json` (bead `7kawe`):

- A hidden channel is left out of Dispatcharr's HDHR, M3U, EPG and XC output
  (`apps/output/`, `apps/hdhr/`) and of its EPG grid (`apps/epg/api_grid.py`).
  M3U auto-sync still updates it. `PATCH /api/channels/channels/{id}/` with
  `{"hidden_from_output": true}` hides it (200, the field echoed).
- `GET /api/channels/channels/`, `.../ids/` and `.../summary/` read the query
  parameter `visibility_filter`, default `active`. `all` returns hidden and
  visible channels, `hidden` only hidden ones, and any other value (the default
  included) only visible ones. It combines with `channel_group` and the other
  filters, and `count` counts what was returned.
- Retrieve, update and delete by id still reach a hidden channel.
- `GET /api/channels/groups/` counts hidden channels in `channel_count`, but
  `min_channel_number` ignores them.

ECM manages channels, so `DispatcharrClient.get_channels` sends
`visibility_filter=all` by default. Without it a hidden channel was invisible to
ECM: the Channel Pipeline duplicated it under `if_exists=skip` and could give a
new channel its number, the prober and struck-stream cleanup skipped its
streams, and a group holding only hidden channels looked empty to the orphaned
group cleanup. `get_channels(include_hidden=False)` sends
`visibility_filter=active` for a reader that must show what downstream clients
see; no backend caller uses it today. The frontend Guide tab, which mirrors
Dispatcharr's TV Guide, filters hidden channels out itself. ECM does not call
`ids/` or `summary/`. An older Dispatcharr without the field does not read the
parameter; that was not checked live, because the harness is pinned to 0.35.1.

## Core Settings (`/api/core/settings/`)

> Added 2026-08-03 alongside the schema correction above — this contract was previously undocumented and its absence was the root cause of bead `q6xjl` (a 404 on every settings-restore key).

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/core/settings/` | List all core/global settings. |
| GET/PUT/PATCH/DELETE | `/api/core/settings/{id}/` | Retrieve / replace / update / delete **one row, by its integer primary key.** |

**The detail route is keyed by the row's integer `id`, not by the setting's `key` string.** `CoreSettingsViewSet` is a plain DRF `ModelViewSet` with the default `pk` lookup — there is no `/api/core/settings/{key}/` route. A key-string URL matches nothing and 404s; this is exactly how bead `q6xjl` failed 7/7 settings on a same-instance restore round-trip.

### List→key→id resolution pattern

Because a backup artifact stores settings as `key -> value` (ids are per-instance and are never carried in an artifact — see `routers/backup.py::_normalize_core_settings`), a restore must resolve each key to the *destination's* row id before it can PATCH anything. ECM does this with `DispatcharrClient.get_core_setting_id_map()` (`backend/dispatcharr_client.py`), used by the run-scoped `CoreSettingIdResolver` (`backend/dbas/importers/settings_agents.py`):

1. **One `GET /api/core/settings/` per restore run** (apply *or* dry-run), never one request per key — the map is fetched lazily and memoized, including the failure case, so a dead destination cannot turn into a per-key fetch storm.
2. Each returned row is `{"id": int, "key": str, "name": str, "value": ...}`; the map is built as `{row["key"]: row["id"]}`.
3. The resolved id is then used for `PATCH /api/core/settings/{id}/` with body `{"value": ...}` — a per-row PATCH, never a bulk PUT that could clobber unrelated keys.

### Bare-list vs. paginated-envelope handling

The live 0.28.2 response is a **bare JSON list** of rows (confirmed by the recorded fixture — 7 rows, non-contiguous ids). `get_core_setting_id_map()` also accepts the alternative shape a paginating destination could return, a DRF-style envelope `{"results": [...], "next": ...}`, and fetches every page until `next` is falsy. A non-null `next` is treated as a more-pages *signal*, not a URL to dereference — each subsequent page is re-requested against the same `/api/core/settings/` path with an incrementing `?page=` query parameter (the client's `_request` convention takes a path, not an arbitrary URL). This assumes Dispatcharr's page-numbered pagination scheme; it would not work if a future version switched to cursor/offset-based pagination.

**20-page cap:** pagination is bounded by `_CORE_SETTINGS_MAX_PAGES = 20`. Exceeding it raises `RuntimeError` loudly rather than silently returning a partial map — a backstop against a misbehaving or infinitely-linking destination, not a fix for a mismatched pagination scheme.

**Drop-don't-guess rule:** a row without a usable string `key` or without an integer `id` is **dropped from the map**, never guessed at. An absent key then makes the caller fail that key explicitly (`DEPENDENCY_UNRESOLVED`); a guessed id would instead risk PATCHing an unrelated setting. (Known documented limitation: if the destination has a duplicate `key` across rows, the later row's id silently wins — last-write-wins, never validated against a live instance.)

## DVR Rules

> Corrected 2026-08-03 (bead `enhancedchannelmanager-lsa0s`). ECM's `dvr_rules` backup category previously targeted `/api/dvr/rules/`, which **does not exist on any Dispatcharr version.** A request to it falls through to the SPA's catch-all route and returns `200 text/html` (the app shell), not a 404 — which is why `get_dvr_rules()` raised a JSON-parse error and every backup silently exported a `_warning` stub for the category instead of failing loudly.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/channels/recurring-rules/` | List recurring recording rules (`RecurringRecordingRule`: `name` + a single `channel` FK + weekly schedule). |
| POST | `/api/channels/recurring-rules/` | Create a recurring rule. |
| DELETE | `/api/channels/recurring-rules/{id}/` | Delete a recurring rule. |

The real recurring-rules resource is `/api/channels/recurring-rules/` — this is what ECM's `dvr_rules` backup/restore category targets. Two related Dispatcharr DVR surfaces are deliberately **not** part of *this* category:

- **Series rules** live inside the `dvr_settings` key of the `/api/core/settings/` blob (the `core_settings` category already carries them) — they are not a separate REST resource.
- **Recordings** (`/api/channels/recordings/`) are recording INSTANCES rather than rule definitions, so they are not `dvr_rules`. They get their **own** category — see [Recordings](#recordings) below. (An earlier note here said they were "out of scope for a config backup" outright; bead `enhancedchannelmanager-ciabe` corrected that. The consequence of the blanket exclusion was that NO category covered recordings at all, so a restore silently produced a replica with none of the operator's scheduled recordings.)
- **`/api/channels/dvr/comskip-config/` exists** (an earlier note here claimed Dispatcharr had no separate comskip endpoint — wrong; it does). But it is **not a usable backup source**: `GET` returns only `{"path": "...", "exists": bool}` — never the `comskip.ini` file *content* — and `POST` takes a multipart `.ini` file upload, not a JSON body. There is nothing to export from it and nothing to restore into it via JSON. Comskip *config values* that ECM does back up live as ordinary keys inside the same `/api/core/settings/` blob (split out client-side by a `comskip`-prefixed key match, not fetched from this endpoint).

The live response for `/api/channels/recurring-rules/` is a **bare JSON list** on 0.28.2 (same shape caveat as core settings above: a destination that paginates this ViewSet would return a DRF `{"results": [...]}` envelope instead, and `get_dvr_rules()` normalizes both shapes to a list).

## Recordings

> Added 2026-08-23 (bead `enhancedchannelmanager-ciabe`). Measured live against **Dispatcharr 0.29.0** (`GET /api/core/version/`); the full capture, including the two behaviours below that the model source does not reveal, is in `backend/tests/fixtures/dispatcharr_recordings_recorded.json`.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/channels/recordings/` | List recording instances. **Bare JSON list**, same pagination caveat as recurring-rules; `get_recordings()` normalizes both shapes. |
| POST | `/api/channels/recordings/` | Schedule a recording. |
| DELETE | `/api/channels/recordings/{id}/` | Delete a recording (204). |

The `Recording` serializer is the whole model: `{id, start_time, end_time, task_id, custom_properties, channel}`. `id` and `task_id` are `readOnly` — `task_id` is Dispatcharr's own celery handle (`dvr-recording-<id>`) and must never be sent on a create.

Three facts that are **not** derivable from the model source and each of which would ship as a defect if assumed:

1. **There is no status column.** The upcoming/completed distinction is not a field. `custom_properties["status"]` exists (`scheduled` / `recording` / `completed` / `interrupted` / `stopped`) but it is a free-form JSONField key the DVR pipeline writes, absent on a manually created row. The only always-present discriminator is the absolute `start_time` — which is also what Dispatcharr itself uses to mean "upcoming" in `BulkDeleteUpcomingRecordingsAPIView` (`Recording.objects.filter(start_time__gt=now)`).
2. **A past-dated create is refused**: `400 {"non_field_errors": ["End time must be in the future."]}`. ECM's own filter gates on `start_time`, which is strictly stricter, so it never hands upstream a create this validator would reject.
3. **The destination rewrites `custom_properties` after the create.** A recording POSTed with `custom_properties: {}` came back from the very next GET carrying `{"poster_logo_id": 316}` that Dispatcharr's artwork pass had written. It is therefore unusable as an identity field; ECM matches recordings on `(channel, start_time, end_time)`, comparing timestamps as parsed instants because the server also re-serializes them (a second-precision `start_time` came back at microsecond precision).

ECM's `upcoming_recordings` category carries only recordings that have not started. Already-started/finished ones name a media file on the source instance's disk and cannot be carried by any API; rule-generated ones are regenerated on the destination by its own hourly `maintain_recurring_recordings` beat from the restored `dvr_rules`. Both exclusions are reported to the operator in the backup run message (ADR-013).

## Key Logo Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/channels/logos/` | List logos (paginated, supports `search` param) |
| POST | `/api/channels/logos/` | Create logo by URL (`{"name": "...", "url": "..."}`) |
| POST | `/api/channels/logos/upload/` | Upload logo file (multipart: `file` + `name` field) |
| GET | `/api/channels/logos/{id}/` | Get single logo |
| PATCH | `/api/channels/logos/{id}/` | Update logo |
| DELETE | `/api/channels/logos/{id}/` | Delete logo |
| DELETE | `/api/channels/logos/bulk-delete/` | Bulk delete (`{"logo_ids": [...]}`) |
| POST | `/api/channels/logos/cleanup/` | Clean unused logos |
| GET | `/api/channels/logos/{id}/cache/` | Get cached logo image |

### Logo Upload (multipart)
```python
response = await client._request(
    "POST", "/api/channels/logos/upload/",
    files={"file": (filename, content_bytes, content_type)},
    data={"name": "Logo Name"},
)
# Returns: {"id": 123, "name": "...", "url": "/data/logos/filename.png", "cache_url": "..."}
```
The file is stored and served by Dispatcharr. The `url` field is a relative path on the Dispatcharr server.

## EPG Sources & Schedules Direct (SD)

Dispatcharr models all EPG sources with a single `EPGSource` resource keyed by a
`source_type` enum: `xmltv`, `schedules_direct`, or `dummy`. Schedules Direct is
**not** a separate mechanism. It is just a `source_type` value with credential fields
and SD-specific account endpoints.

### EPG source CRUD

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/epg/sources/` | List EPG sources |
| POST | `/api/epg/sources/` | Create (`source_type` required) |
| GET/PATCH/DELETE | `/api/epg/sources/{id}/` | Retrieve / update / delete |
| POST | `/api/epg/import/` | Trigger import (`{"id": source_id}`) |

**Schedules Direct credential fields** (on the source body):

- `source_type`: `"schedules_direct"`
- `username`: SD account username
- `password`: SD account password. It is **write-only**: Dispatcharr never returns it
  and SHA1-hashes it at fetch time. ECM uses preserve-on-omit: omit `password`
  on PATCH to keep the stored one.
- `custom_properties` (JSON bag): `logo_style` (`dark`/`white`/`gray`/`light`),
  `poster_style`, `auto_apply_epg_logos`, `fetch_posters`. The SD lineups GET also
  surfaces read-only `sd_changes_remaining` / `sd_changes_reset_at`.

> Migration note: older Dispatcharr stored a single `api_key` for SD. That field
> was **removed** (Dispatcharr migration `0024`) in favor of `username`/`password`.

### Schedules Direct account/lineup endpoints

Lineups live on the SD account, not Dispatcharr's DB. Each call below
authenticates to SD live and is rate-limited **by SD** (lineup adds ~6/24h;
full refresh ~200 requests/2h). Do not wrap these in retry/polling loops.

| Method | Path | Body / returns |
|--------|------|----------------|
| GET | `/api/epg/sources/{id}/sd-lineups/` | → `{lineups, max_lineups, changes_remaining, changes_reset_at}` |
| POST | `/api/epg/sources/{id}/sd-lineups/` | `{"lineup": "USA-NJ29486-X"}` (admin) |
| DELETE | `/api/epg/sources/{id}/sd-lineups/` | `{"lineup": "..."}` (admin) |
| POST | `/api/epg/sources/{id}/sd-lineups/search/` | `{"country": "USA", "postalcode": "07030"}` → `{lineups:[{lineup,name,transport,location,headend}]}` |
| GET | `/api/epg/programs/{id}/poster/` | SD program poster image (AllowAny on Dispatcharr) |

After adding a lineup, Dispatcharr fetches station metadata so channels can be
matched before the next full schedule pull.
## Stream list: no stale-only filter

**Measured, not assumed.** Bead `enhancedchannelmanager-3s8xh.1`, 2026-12-18,
against a disposable Dispatcharr **0.34.1** container
(`ghcr.io/dispatcharr/dispatcharr:dev`, digest
`sha256:e129215e616ce34c47eb326f8ef08b278c1a1830ea05fcd82bf7b457ea936734`,
`/api/core/version/` timestamp `20261125145916`) seeded with 8 synthetic
streams, 3 of them `is_stale=True`.

- `GET /api/schema/?format=json` declares these query parameters for
  `GET /api/channels/streams/`: `channel_group_name`, `m3u_account`,
  `m3u_account_is_active`, `m3u_account_name`, `name`, `ordering`, `page`,
  `page_size`, `search`, `tvg_id`. There is no `is_stale`.
- The schema is not the whole contract: `StreamViewSet.get_queryset`
  (`apps/channels/api_views.py`) also reads `assigned`, `unassigned`,
  `channel_group`, `hide_stale`, `is_catchup` and `is_radio` straight from the
  query string, undeclared. `is_catchup`, which ECM already uses, is one of
  them.
- Live list counts: no parameter `8`; `is_stale=true`, `is_stale=True`,
  `is_stale=1` and `only_stale=true` all `8` (ignored without an error);
  `hide_stale=true` `5`, with no stale stream in the page.

So no request returns **only** stale streams. `hide_stale` excludes them, and
an unknown parameter is silently ignored, so a request that looks like a stale
filter scans everything. ECM therefore reads the whole stream list to find
stale streams (`backend/provider_stream_scan.py`: page 1 alone, then the rest
at most 4 requests at a time), and `GET /api/streams/stale-ids` caches the
result with stale-while-revalidate. Recorded evidence:
`backend/tests/fixtures/dispatcharr_streams_list_filters_recorded.json`. The
page-size cap on this endpoint is `max_page_size = 10000`
(`StreamPagination`). Re-run this measurement before relying on a stale-only
filter in a later version.

## Stream User-Agent

ECM's `stream_user_agent=dispatcharr` resolution follows the normal live proxy:
stream `m3u_account` integer/null → account `user_agent` integer/null → nonempty
core UserAgent `user_agent` string. If the account has none, select the core
settings row with `key=stream_settings`, then `value.default_user_agent`, and
resolve that ID against the bare UserAgent array. `is_active` is not a filter.
Core StreamProfile UA is not consulted on normal live playback; M3U connection
profiles and core StreamProfiles are different resources.

Verified source at Dispatcharr v0.30.0 commit
`cd3f6c509d74ad7618d870e5673476928d528de9`:

- [Live URL resolution, lines 61-143](https://github.com/Dispatcharr/Dispatcharr/blob/cd3f6c509d74ad7618d870e5673476928d528de9/apps/proxy/live_proxy/url_utils.py#L61-L143)
- [Account UA, lines 117-139](https://github.com/Dispatcharr/Dispatcharr/blob/cd3f6c509d74ad7618d870e5673476928d528de9/apps/m3u/models.py#L117-L139)
- [Global default, lines 424-470](https://github.com/Dispatcharr/Dispatcharr/blob/cd3f6c509d74ad7618d870e5673476928d528de9/core/models.py#L424-L470)
- [Version fallback, lines 25-28](https://github.com/Dispatcharr/Dispatcharr/blob/cd3f6c509d74ad7618d870e5673476928d528de9/core/utils.py#L25-L28)
- [Corrected TiviMate seed](https://github.com/Dispatcharr/Dispatcharr/blob/cd3f6c509d74ad7618d870e5673476928d528de9/core/migrations/0011_fix_stream_profiles_and_user_agents.py)

Fixture-backed tests use `dispatcharr_stream_provider_channel_number.json` and
`bd_g8tyd/dispatcharr_v0282_m3u_account_server_group.json` for recorded stream and
account shapes. `dispatcharr_core_settings_recorded.json` proves the bare array
of `{id,key,name,value}` rows only: its values were replaced during sanitization.
Tests explicitly label nested `default_user_agent` and UserAgent records as
source-derived synthetic cases, not new live captures.

Absent/empty/unresolved optional UA records fall through. Required configuration
fetch errors or malformed response/header values stop the operation with a safe
diagnostic. Configuration reads are bounded and cached only within one resolver
operation, never globally. Overrides perform no UA configuration reads. Probe
substeps and transient ffprobe retries reuse the same resolved string.

Without a configured UA, ECM uses `Dispatcharr/{version}` from the existing
`GET /api/core/version/` metadata endpoint. If metadata is unavailable or invalid,
it explicitly logs and sends `Dispatcharr/unknown`. This is ECM's compatibility
fallback, not a claim of exact equivalence with an unknown Dispatcharr release
(older releases such as 0.28.2 could fail when the global default was missing).

## Stream stats push (`stream_stats`)

With **Reflect stream stats to Dispatcharr** (`push_stream_stats_to_dispatcharr`,
default off) ECM writes into a stream's `stream_stats` JSON with
`GET /api/channels/streams/{id}/` then `PATCH` of the merged object, so keys
Dispatcharr wrote itself (`pixel_format`, `audio_bitrate`, ...) are kept. 0.28.x
has no conditional update (see above), so a Dispatcharr write between the GET and
the PATCH can be lost. Implementation: `StreamProber._push_stats_to_dispatcharr`.

**Tech keys**, after each successful probe: `resolution`, `width`, `height`,
`video_codec`, `audio_codec`, `audio_channels`, `ffmpeg_output_bitrate`,
`source_fps`, `stream_type` (only those ECM measured), plus
`stream_stats_updated_at`.

**Health keys** (GH #1062), the names Dispatcharr `stats_metric` rules and
Teamarr's `measured_dead_or_blank` already read:

| Key | Written as | When |
|-|-|-|
| `alive` | `true` | Every successful probe. |
| `alive` | `false` | A failed or timed-out probe once the stream's consecutive failures reach **Strike threshold** (`strike_threshold`, default 3). `alive: false` is written when a stream failure finds the consecutive-failure count at or above the strike threshold; below it nothing is written. With the strike rule off (0) `alive: false` is never written. Failures that are not stream evidence never write it (`is_probe_stream_evidence`: `SSRFError` policy refusals, a transient `DNSResolutionError`, `StreamUserAgentError`, `ResolutionDetectionError`); they are saved as `probe_status: "error"` and do not count as strikes (`enhancedchannelmanager-q7yir`). A permanent `DNSResolutionError` (`transient` false, set only for a known-permanent answer: `EAI_NONAME`, `EAI_NODATA` where the platform defines it, a resolver answer with no address, or a hostname that cannot be encoded) is a stream failure: it counts as a strike and can write `alive: false`. Every other lookup failure (`EAI_AGAIN`, `EAI_FAIL` such as a resolver answering REFUSED, `EAI_SYSTEM`, `OSError`, `socket.herror`) is transient: retried by the outbound transport, then saved as `error`. Lowering the threshold or setting 0 does not retract a written `alive: false`; only a success does. |
| `blank_detected` | `true` / `false` | A successful probe with **Black screen detection** on, or the **Black Screen Scan** task, when detection gave a definitive answer. An indeterminate result (timeout, no video samples) and detection being off write nothing, leaving the previous value. |

Skipped, capacity-deferred and cancelled probes write nothing. A failed probe
writes only `alive` (not `stream_stats_updated_at`, and no tech keys), and the
Black Screen Scan writes only `blank_detected`. These health-only writes are
change-only: ECM skips the `PATCH` when Dispatcharr already holds the values,
and skips the `GET` too when this ECM process already read or wrote them for
that stream (memory cleared on restart and whenever the setting is seen off).
If something else rewrites the keys, ECM rewrites them on the stream's next
change of state or after a restart. A failed write is retried on the next probe.
