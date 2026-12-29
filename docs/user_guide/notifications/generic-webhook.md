# Send Alerts to Any Tool with a Generic Webhook

A **generic webhook** destination POSTs every alert ECM raises to a URL you choose, as one JSON document in a fixed, versioned shape. Use it to feed Home Assistant, n8n, Node-RED, Gotify (through a small relay), or your own script. The receiving tool decides what to do with each alert.

A webhook destination is an alert method like Discord or Telegram: it has its own **Severities** and **Alert categories**, and you can add as many as you need.

## Add a webhook destination

1. Go to **Settings → Notification Settings → Alert Methods** and click **Add Discord, Telegram or webhook**.
2. Enter a **Name**, for example `Home Assistant`, and set **Type** to **Generic webhook (JSON)**.
3. Paste the receiver's URL into **Webhook URL**.
4. Optional: click **Add header** for each HTTP header the receiver needs, for example `Authorization` with the value `Bearer <token>`. Headers need an `https://` URL. ECM sets the framing headers itself (`Host`, `Content-Type`, `Content-Length` and the like), and refuses the proxy-forwarding headers `Forwarded`, `X-Real-IP` and any `X-Forwarded-*`. A `User-Agent` header you add replaces ECM's own.
5. Optional: change **Timeout (seconds)** (1 to 30, default 10). This is the limit for the whole delivery, from connecting to reading the answer; a receiver that has not finished by then counts as a failed delivery.
6. Choose **Severities** and **Alert categories** ([how these work](index.md#choose-what-each-destination-receives)) and leave **Enabled** ticked.
7. Click **Add destination**, then use the row's send icon to send a test alert.

**Verifying it works:** the test alert arrives at your receiver with `"category": "test"`. A failure toast gives a short reason, for example *"The webhook answered HTTP 401"* (check the header), *"The webhook answered with a redirect … redirects are not followed"* (use the final URL), or *"refused by the outbound address policy"* (see [Which URLs are allowed](#which-urls-are-allowed)).

### Examples

| Receiver | URL | Headers |
|-|-|-|
| Home Assistant webhook trigger | `http://homeassistant.local:8123/api/webhook/<webhook_id>` | None. The webhook id in the URL is the secret |
| n8n Webhook node with Header Auth | `https://n8n.example.com/webhook/<path>` | The header name and value you set on the node's credential |
| Your own HTTPS endpoint with a bearer token | `https://alerts.example.com/ecm` | `Authorization: Bearer <token>` |

## The payload: `ecm.alert.v1`

Every delivery is an HTTP `POST` with `Content-Type: application/json` and this body:

This is an M3U refresh alert:

```json
{
  "schema_version": "ecm.alert.v1",
  "event_id": "2b0f4f0e-7a3c-4d43-9a8b-3b9a1e0c2d11",
  "timestamp": "2026-12-02T09:15:42Z",
  "severity": "success",
  "category": "m3u_refresh",
  "source": "Provider B",
  "entity_id": "7",
  "title": "M3U Refresh: Provider B",
  "message": "Successfully refreshed M3U account 'Provider B' in 12.4s",
  "metadata": {"account_id": 7, "account_name": "Provider B", "duration": 12.4},
  "ecm_version": "0.18.2-0139"
}
```

| Field | Type | Meaning |
|-|-|-|
| `schema_version` | string | Always `ecm.alert.v1`. Check it before reading anything else |
| `event_id` | string (UUID) | Random id for this delivery, for de-duplication and logs |
| `timestamp` | string | When ECM sent it, ISO 8601 UTC, whole seconds, `Z` suffix |
| `severity` | string | `info`, `success`, `warning` or `error` |
| `category` | string | The alert category: `epg_refresh`, `m3u_refresh`, `probe_failures`, `task_results`, `channel_pipeline`, `dbas_backup`, `dbas_sync`, `emby`, `profile_conflicts`, `other`; or `digest`, `m3u_digest` or `test` (below) |
| `source` | string or null | The name of the one item the alert is about (see below). Credentials in it are masked. `null` when there is no single item |
| `entity_id` | string or null | That item's id, as a string. `null` when there is no single item |
| `title` | string | Short headline; may be empty. Credentials inside URLs are masked |
| `message` | string | The alert text, plain text with line breaks. Credentials inside URLs are masked |
| `metadata` | object | Extra context, which varies by category. Credential-named keys carry `***REDACTED***`, and credentials inside URLs are masked |
| `ecm_version` | string | The ECM build that sent it, or `unknown` |

A text value (`title`, `message`, `source`, `entity_id` or a string in `metadata`) longer than 4,096 characters is cut and ends in `…`. A whole number too large to write out (more than about 4,200 digits) is sent as `null`.

**`source` and `entity_id`.** ECM fills these only from values the alert already carries, and the same values stay in `metadata`:

| Alert | `source` | `entity_id` |
|-|-|-|
| EPG refresh (`epg_refresh`) | The EPG source name | The EPG source id |
| M3U refresh (`m3u_refresh`) | The M3U account name | The M3U account id |
| A scheduled task's result, whatever its category | The task name, for example `Stream Probe` | The task id, for example `stream_probe` |
| Everything else, including a manual stream probe over many streams | `null` | `null` |

An id is unique only within its category: EPG source `4` and M3U account `4` are different items. `entity_id` can be set while `source` is `null`, for example when a refresh failed to start before ECM knew the source's name.

The machine-readable JSON Schema is [`docs/schemas/ecm.alert.v1.json`](https://github.com/MotWakorb/enhancedchannelmanager/blob/dev/docs/schemas/ecm.alert.v1.json).

**Versioning.** `ecm.alert.v1` only grows. A later ECM may add fields, new `category` values, or fill `source` and `entity_id` for more kinds of alert, without changing `schema_version`. Your receiver must ignore fields it does not know and treat an unknown `category` like `other`. Removing or changing the type of a field would ship as `ecm.alert.v2`.

### Digests

Like every destination, a webhook receives alerts in batches: ECM holds alerts for 30 seconds from the first one, then sends one delivery. A single alert is sent as shown above. Several alerts arrive as one document with `"category": "digest"`, the most severe event's severity, and the individual alerts inside `metadata`. Each event has the same `severity`, `category`, `source`, `entity_id`, `title`, `message` and `metadata` fields as a single alert. The digest's own `source` and `entity_id` are set only when every alert in it is about the same item (same category, name and id); otherwise they are `null`:

```json
{
  "schema_version": "ecm.alert.v1",
  "event_id": "a7e3c0d2-1f4b-4c39-8d0e-5b6a7c8d9e0f",
  "timestamp": "2026-12-02T09:16:12Z",
  "severity": "warning",
  "category": "digest",
  "source": null,
  "entity_id": null,
  "title": "ECM Digest (1 succeeded, 1 warnings)",
  "message": "⚠️ EPG Refresh: Guide A: EPG refresh for 'Guide A' timed out after 600s - refresh may still be in progress\n✅ M3U Refresh: Provider B: Successfully refreshed M3U account 'Provider B' in 12.4s",
  "metadata": {
    "message_count": 2,
    "counts": {"success": 1, "error": 0, "warning": 1, "info": 0},
    "events": [
      {"severity": "warning", "category": "epg_refresh", "source": "Guide A", "entity_id": "4", "title": "EPG Refresh: Guide A", "message": "EPG refresh for 'Guide A' timed out after 600s - refresh may still be in progress", "metadata": {"source_id": 4, "source_name": "Guide A", "timeout": true}},
      {"severity": "success", "category": "m3u_refresh", "source": "Provider B", "entity_id": "7", "title": "M3U Refresh: Provider B", "message": "Successfully refreshed M3U account 'Provider B' in 12.4s", "metadata": {"account_id": 7, "account_name": "Provider B", "duration": 12.4}}
    ],
    "events_omitted": 0
  },
  "ecm_version": "0.18.2-0139"
}
```

`events` holds at most 50 alerts; `events_omitted` counts the rest.

### The M3U change digest

The scheduled M3U change digest (**Settings → M3U Digest**) can also go to webhooks. Tick **Send digest to webhooks** under **Webhook Notification**. It is off by default, and saved digest settings from before this option keep it off. Like the Discord copy, each enabled webhook destination receives the digest when its **Info** severity is ticked and its **M3U refreshes** category accepts at least one account in the digest. **Send Test Digest** sends to the same destinations.

Each such destination gets one document per digest, separate from the 30-second alert batching above, with `"category": "m3u_digest"` and severity `info`. `entity_id` is the M3U account id when every change in the digest is from one account, otherwise `null`; `source` is always `null`, because ECM does not store the account name with a change. This example was produced by ECM's own digest builder:

```json
{
  "schema_version": "ecm.alert.v1",
  "event_id": "5d0c2a8e-6f1b-4f3e-9b8a-2c4d6e8f0a1b",
  "timestamp": "2026-12-02T09:00:03Z",
  "severity": "info",
  "category": "m3u_digest",
  "source": null,
  "entity_id": null,
  "title": "M3U Digest: 3 changes across 2 accounts",
  "message": "3 changes since 2026-12-01 08:00 UTC across 2 M3U accounts: 1 group added, 1 group removed, 3 streams added, 0 streams removed.",
  "metadata": {
    "since": "2026-12-01T08:00:00Z",
    "is_test": false,
    "detailed": true,
    "change_count": 3,
    "account_count": 2,
    "totals": {"groups_added": 1, "groups_removed": 1, "streams_added": 3, "streams_removed": 0},
    "accounts": [
      {"account_id": 7, "change_count": 2, "groups_added": 0, "groups_removed": 1, "streams_added": 3, "streams_removed": 0},
      {"account_id": 9, "change_count": 1, "groups_added": 1, "groups_removed": 0, "streams_added": 0, "streams_removed": 0}
    ],
    "accounts_omitted": 0,
    "changes": [
      {"account_id": 7, "change_type": "streams_added", "group_name": "UK Sports", "count": 3, "enabled": true, "change_time": "2026-12-02T08:41:07Z", "stream_names": ["Sky Sports Main Event", "Sky Sports F1", "TNT Sports 1"], "stream_names_omitted": 0},
      {"account_id": 7, "change_type": "group_removed", "group_name": "Test Channels", "count": 2, "enabled": true, "change_time": "2026-12-02T08:40:55Z", "stream_names": [], "stream_names_omitted": 0},
      {"account_id": 9, "change_type": "group_added", "group_name": "US News", "count": 12, "enabled": true, "change_time": "2026-12-02T07:15:00Z", "stream_names": [], "stream_names_omitted": 0}
    ],
    "changes_omitted": 0
  },
  "ecm_version": "0.18.2-0141"
}
```

| `metadata` field | Meaning |
|-|-|
| `since` | Start of the period the digest covers, UTC |
| `is_test` | `true` for **Send Test Digest** with no changes to report; the counts are then 0 and the lists empty |
| `detailed` | The digest's **Show detailed list** setting. When it is off, `changes` is empty |
| `change_count`, `account_count` | Changes and M3U accounts in the digest, after its content filters and its include and exclude patterns |
| `totals` | Groups added and removed (one per change), and streams added and removed (the changes' counts), over every change |
| `accounts` | The same counts per M3U account, by account id; at most 50, with `accounts_omitted` counting the rest |
| `changes` | The newest changes, at most 100, with `changes_omitted` counting the rest. `change_type` is `group_added`, `group_removed`, `streams_added` or `streams_removed`. `stream_names` holds at most 5 names, with `stream_names_omitted` counting the rest |

Group and stream names are cut to 100 characters. Credentials in them (a URL with a user name and password, a `password=` value) are masked before they are cut, so a cut never leaves part of a secret behind. The digest's delivery uses the same address checks, no-redirect rule and timeout as every other webhook delivery. A delivery that fails is not retried; the digest run reports which delivery methods failed.

## Which URLs are allowed

The URL must be an absolute `http://` or `https://` URL without a user name or password in it (put credentials in a header) and without a `#fragment`. ECM checks the address with the same outbound address policy it uses for cloud backup targets and EPG downloads:

- Cloud metadata (`169.254.169.254`, and `100.100.100.200`, `168.63.129.16` and `192.0.0.192`, and IPv6 ones such as `fd00:ec2::254`), link-local and multicast addresses are always refused.
- Private LAN addresses (`10.x`, `172.16-31.x`, `192.168.x`), `100.64.x`, IPv6 unique-local addresses (`fc00::/7`, such as `fd00::` addresses) and loopback are allowed in the default **LAN-friendly** mode and refused in **public-only** mode.
- A host name is checked against every address it resolves to; one refused address refuses the URL.

The check runs when you save and again on every delivery, and ECM connects to the address it checked, so a DNS change cannot redirect alerts to a refused address. ECM never follows a redirect from a webhook: a `3xx` answer is a failed delivery.

**Success** is any `2xx` answer. ECM reads at most 4 KB of the response body and does not retry a failed delivery.

## Secrets

The **Webhook URL** and every **header value** are stored as secrets:

- The list and the API return them as `********`; header names stay visible.
- When you edit the destination, the URL box and each header value start empty. Leave a box empty to keep the saved value. If you change the URL, type the header values again: a saved header value is only ever sent to the URL it was entered for.
- A standard backup stores `***REDACTED***` instead; a restore onto this instance fills them back in for the same destination (same URL). Otherwise they are not restored: after a DBAS restore the destination comes back switched off and the restore result lists the fields to re-enter (`webhook_url`, `headers.<Name>`); after a ZIP restore the destination refuses to send until you edit it and re-enter them. A saved header value is never paired with a URL from a backup that differs from this instance's.
- The URL, and any header value that looks like a credential, are written to the log as `***REDACTED***`. A header counts as a credential when its name is `Authorization` or `Cookie` or contains `token`, `key`, `secret`, `auth`, `signature`, `pass`, `api` or `client-id` and its value is at least 4 characters, or when its value is 16 characters or longer. Short ordinary values such as `Priority: 4` are left alone, so they do not blank out matching text elsewhere in the log. Values are only registered once the destination has been saved.

## Per-task toggles

A scheduled task's **Webhook** box (**Settings → Scheduled Tasks → Edit**, under **Notification Channels**) decides whether that task's results go to webhook destinations at all. It covers every webhook destination, the way the **Discord** box covers every Discord destination, and it is ticked by default, including on tasks that existed before the box was added. The task's **Email / Discord / Telegram** boxes do not affect webhooks. Within what the task lets through, use each destination's **Severities** and **Alert categories** to choose what it receives.
