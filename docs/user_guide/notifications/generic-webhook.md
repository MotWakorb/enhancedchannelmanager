# Send Alerts to Any Tool with a Generic Webhook

A **generic webhook** destination POSTs every alert ECM raises to a URL you choose, as one JSON document in a fixed, versioned shape. Use it to feed Home Assistant, n8n, Node-RED, Gotify (through a small relay), or your own script. The receiving tool decides what to do with each alert.

A webhook destination is an alert method like Discord or Telegram: it has its own **Severities** and **Alert categories**, and you can add as many as you need.

## Add a webhook destination

1. Go to **Settings → Notification Settings → Alert Methods** and click **Add Discord, Telegram or webhook**.
2. Enter a **Name**, for example `Home Assistant`, and set **Type** to **Generic webhook (JSON)**.
3. Paste the receiver's URL into **Webhook URL**.
4. Optional: click **Add header** for each HTTP header the receiver needs, for example `Authorization` with the value `Bearer <token>`. Headers need an `https://` URL.
5. Optional: change **Timeout (seconds)** (1 to 30, default 10). This is the limit for the whole delivery, from connecting to reading the answer; a receiver that has not finished by then counts as a failed delivery.
6. Choose **Severities** and **Alert categories** ([how these work](index.md#choose-what-each-destination-receives)) and leave **Enabled** ticked.
7. Click **Add destination**, then use the row's send icon to send a test alert.

**Verifying it works:** the test alert arrives at your receiver with `"source": "test"`. A failure toast gives a short reason, for example *"The webhook answered HTTP 401"* (check the header), *"The webhook answered with a redirect … redirects are not followed"* (use the final URL), or *"refused by the outbound address policy"* (see [Which URLs are allowed](#which-urls-are-allowed)).

### Examples

| Receiver | URL | Headers |
|-|-|-|
| Home Assistant webhook trigger | `http://homeassistant.local:8123/api/webhook/<webhook_id>` | None. The webhook id in the URL is the secret |
| n8n Webhook node with Header Auth | `https://n8n.example.com/webhook/<path>` | The header name and value you set on the node's credential |
| Your own HTTPS endpoint with a bearer token | `https://alerts.example.com/ecm` | `Authorization: Bearer <token>` |

## The payload: `ecm.alert.v1`

Every delivery is an HTTP `POST` with `Content-Type: application/json` and this body:

```json
{
  "schema": "ecm.alert.v1",
  "event_id": "2b0f4f0e-7a3c-4d43-9a8b-3b9a1e0c2d11",
  "sent_at": "2026-12-01T12:30:00Z",
  "severity": "error",
  "source": "epg_refresh",
  "title": "EPG refresh failed",
  "message": "Source Guide A returned HTTP 502",
  "details": {"source_id": 4},
  "ecm_version": "0.18.2-0138"
}
```

| Field | Type | Meaning |
|-|-|-|
| `schema` | string | Always `ecm.alert.v1`. Check it before reading anything else |
| `event_id` | string (UUID) | Random id for this delivery, for de-duplication and logs |
| `sent_at` | string | When ECM sent it, ISO 8601 UTC, whole seconds, `Z` suffix |
| `severity` | string | `info`, `success`, `warning` or `error` |
| `source` | string | The alert category: `epg_refresh`, `m3u_refresh`, `probe_failures`, `task_results`, `channel_pipeline`, `dbas_backup`, `dbas_sync`, `emby`, `profile_conflicts`, `other`; or `digest` or `test` (below) |
| `title` | string | Short headline; may be empty |
| `message` | string | The alert text, plain text with line breaks |
| `details` | object | Extra context, which varies by source. Credential-named keys carry `***REDACTED***`, and credentials inside URLs are masked |
| `ecm_version` | string | The ECM build that sent it, or `unknown` |

The machine-readable JSON Schema is [`docs/schemas/ecm.alert.v1.json`](https://github.com/MotWakorb/enhancedchannelmanager/blob/dev/docs/schemas/ecm.alert.v1.json).

**Versioning.** `ecm.alert.v1` only grows. A later ECM may add fields or new `source` values without changing `schema`, so your receiver must ignore fields it does not know and treat an unknown `source` like `other`. Removing or changing the type of a field would ship as `ecm.alert.v2`.

### Digests

Like every destination, a webhook receives alerts in batches: ECM holds alerts for 30 seconds from the first one, then sends one delivery. A single alert is sent as shown above. Several alerts arrive as one document with `"source": "digest"`, the most severe event's severity, and the individual alerts inside `details`:

```json
{
  "schema": "ecm.alert.v1",
  "event_id": "a7e3c0d2-1f4b-4c39-8d0e-5b6a7c8d9e0f",
  "sent_at": "2026-12-01T12:31:00Z",
  "severity": "error",
  "source": "digest",
  "title": "ECM Digest (1 succeeded, 1 failed)",
  "message": "❌ EPG refresh failed: Source Guide A returned HTTP 502\n✅ M3U refresh complete: 1,204 streams",
  "details": {
    "message_count": 2,
    "counts": {"success": 1, "error": 1, "warning": 0, "info": 0},
    "events": [
      {"severity": "error", "source": "epg_refresh", "title": "EPG refresh failed", "message": "Source Guide A returned HTTP 502", "details": {"source_id": 4}},
      {"severity": "success", "source": "m3u_refresh", "title": "M3U refresh complete", "message": "1,204 streams", "details": {}}
    ],
    "events_omitted": 0
  },
  "ecm_version": "0.18.2-0138"
}
```

`events` holds at most 50 alerts; `events_omitted` counts the rest.

## Which URLs are allowed

The URL must be an absolute `http://` or `https://` URL without a user name or password in it (put credentials in a header) and without a `#fragment`. ECM checks the address with the same outbound address policy it uses for cloud backup targets and EPG downloads:

- Cloud metadata (`169.254.169.254`), link-local, multicast and IPv6 unique-local addresses are always refused.
- Private LAN addresses (`10.x`, `172.16-31.x`, `192.168.x`), `100.64.x` and loopback are allowed in the default **LAN-friendly** mode and refused in **public-only** mode.
- A host name is checked against every address it resolves to; one refused address refuses the URL.

The check runs when you save and again on every delivery, and ECM connects to the address it checked, so a DNS change cannot redirect alerts to a refused address. ECM never follows a redirect from a webhook: a `3xx` answer is a failed delivery.

**Success** is any `2xx` answer. ECM reads at most 4 KB of the response body and does not retry a failed delivery.

## Secrets

The **Webhook URL** and every **header value** are stored as secrets:

- The list and the API return them as `********`; header names stay visible.
- When you edit the destination, the URL box and each header value start empty. Leave a box empty to keep the saved value. If you change the URL, type the header values again: a saved header value is only ever sent to the URL it was entered for.
- A standard backup stores `***REDACTED***` instead; a restore onto this instance fills them back in for the same destination (same URL). Otherwise they are not restored: after a DBAS restore the destination comes back switched off and the restore result lists the fields to re-enter (`webhook_url`, `headers.<Name>`); after a ZIP restore the destination refuses to send until you edit it and re-enter them. A saved header value is never paired with a URL from a backup that differs from this instance's.
- The URL, and any header value that looks like a credential, are written to the log as `***REDACTED***`. A header counts as a credential when its name is `Authorization` or `Cookie` or contains `token`, `key`, `secret`, `auth`, `signature` or `password`, or when its value is 16 characters or longer. Short ordinary values such as `Priority: 4` are left alone, so they do not blank out matching text elsewhere in the log. Values are only registered once the destination has been saved.

## Per-task toggles

A webhook has no per-task toggle, like ntfy: a scheduled task's **Email / Discord / Telegram** boxes do not affect it. Use the destination's **Severities** and **Alert categories** to choose what it receives.
