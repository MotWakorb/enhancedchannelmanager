# Emby Integration

> This is the Emby-specific deep dive. For the at-a-glance comparison of all
> three media-server integrations (Emby, Plex, Jellyfin), start at the
> [Integrations overview](index.md).

ECM polls your Emby server's live-session feed (`GET /Sessions`) and
cross-references it against ECM's own bandwidth telemetry. When a viewer is
watching an ECM-managed channel *through* Emby, ECM otherwise sees only the
Emby server's IP. Every Emby viewer collapses into one "Emby server"
identity. This integration recovers the real Emby username so the Stats page
attributes each session to the person actually watching.

## Prerequisites

Before you start, confirm:

1. **An Emby server you administer.** You need Dashboard access to create an
   API key. A regular Emby user account is not enough.
2. **Network reach from the ECM container to the Emby server.** ECM makes an
   *outbound* connection to the Emby URL you configure. Emby does not need
   to reach ECM. See [Network requirements](#network-requirements).
3. **ECM admin access** (when ECM authentication is enabled). The Emby
   settings and the Test Connection action are admin-only, because saving and
   testing involve handling a secret (the API key).

## How to get an Emby API key

1. Open the **Emby Dashboard** (the gear/settings menu, top-right in Emby
   Web).
2. Go to **Advanced → API Keys** (older Emby builds: **Expert → API Keys**).
3. Click **New API Key** (the **+** button).
4. Give it a recognizable name so it's identifiable in Emby's audit log
   (e.g. `ECM attribution`).
5. Copy the generated key. It is a 32-character hex string.

This is a **server-local API key**, not a user password and not a
Connect/account credential. It grants programmatic access scoped to *this*
Emby server. ECM only ever calls the read-only `/Sessions` endpoint with it.
If you ever need to revoke ECM's access, delete this key from the same
Dashboard screen. ECM's attribution simply stops; nothing else breaks.

> **Token model in one line:** one server-local API key per Emby server,
> created by you in the Emby Dashboard, used by ECM only to read the live
> session list.

## Configure it in ECM Settings

1. In ECM: **Settings → Integrations → Emby**.
2. **Enable** the Emby toggle.
3. **Base URL**: the URL of your Emby server as reachable *from the ECM
   container*. Examples:
   - `http://emby:8096` (Docker service name on the same network)
   - `http://192.168.1.50:8096` (LAN IP)
   - `https://emby.example.com` (reverse-proxy with TLS)

   ECM keeps only the scheme, host and port. When you save or test, any path,
   query string or fragment is dropped: `http://proxy.example.com/emby` is
   stored as `http://proxy.example.com`. A reverse proxy must therefore serve
   Emby at the root of its host or port.
4. **API Key**: paste the key from the Emby Dashboard.
5. Click **Test Connection**. A green result means ECM reached Emby and the
   key authenticated. See [Troubleshooting](#troubleshooting) for failure
   modes.
6. **Save**.

Attribution begins on the next telemetry poll cycle (within ~5 seconds; see
[How matching works](#how-matching-works)). You do not need to restart ECM.

### Re-saving without re-entering the key

The API key field uses a **preserve-on-omit** contract: if you change the
toggle or anything else and save *without* re-typing the key, ECM keeps the
previously stored key. The Settings response never returns the stored key back to
the browser. It only reports whether one is configured.

**Changing the Base URL needs the key again.** ECM sends the stored key only
to the Base URL it was saved with. If you change the Base URL, type the key in
the same save. The page shows a hint under the key field and will not save
until you do; an API client gets a 400 naming `emby_api_key`. Clearing the
Base URL to turn the integration off needs no key.

## What attribution looks like in Stats

Once Emby is enabled and Test Connection succeeds:

- **Connected Clients (Active Channels):** each viewer row shows the Emby
  username with a **"via Emby"** badge instead of a bare IP. When several
  people watch the same channel through Emby, all their names appear on that
  channel's row.
- **User Stats / Watch Time:** per-user watch-time aggregates use the Emby
  username as the display name. The `attribution_source` field marks the row
  as Emby-attributed so the UI can render the badge.
- **Client IP:** ECM surfaces the *real* requesting-device IP that Emby
  reported for the session (`RemoteEndPoint`) as a separate field, distinct
  from the Dispatcharr connection IP ECM itself observes.

If a session can't be matched to any Emby viewer, the row simply shows the IP
as before. Attribution is additive: it never hides a session, it only
enriches the ones it can identify.

## How matching works

ECM caches the Emby `/Sessions` response for **5 seconds** (the cache TTL,
matched to the telemetry poll cadence). Within that window every internal
lookup hits the cache, so enabling Emby adds at most one `/Sessions` request
to Emby roughly every 5 seconds regardless of how many channels or viewers
are active. Concurrent lookups during a cache miss collapse to a single
upstream request (a thundering-herd guard), and a brief Emby outage falls
back to the last-known session list rather than blanking attribution.

For each active ECM session, ECM matches against the live Emby sessions in
tiers: channel-name match first (Emby renders live TV as
`"<number> | <channel>"`, e.g. `"408 | ESPN"`), then channel-number, then a
fuzzy stream-name fallback. The fuzzy fallback is the loosest tier and is
used only for direct same-host playback; the strict channel tiers do the
heavy lifting for normal live-TV viewing.

### Safe poll rate

You do not configure the poll rate. It is driven by ECM's bandwidth
telemetry cycle and bounded by the 5-second session cache. **The cache is the
rate limiter:** even under heavy concurrent attribution, Emby sees about one
`/Sessions` call every 5 seconds. There is no operator knob that can make ECM
poll Emby faster than the cache TTL allows, so there is no thundering-herd
risk to your Emby server from this integration.

## Network requirements

- ECM initiates an **outbound** HTTP(S) connection from the ECM container to
  the Base URL you configure. Emby never initiates a connection to ECM.
- The Base URL must be reachable from *inside* the ECM container, which is not
  always the same as from your desktop. To verify reach from the container:

  ```bash
  docker exec ecm-ecm-1 python3 -c "import urllib.request; print(urllib.request.urlopen('http://192.168.1.50:8096/System/Info/Public', timeout=5).read().decode())"
  ```

  The ECM image ships no `curl` and no `wget`, so a `docker exec` into it that
  calls either one answers `executable file not found`, which says nothing
  about Emby. `python3` is always present; it is what runs ECM.

  A JSON blob means the container can reach Emby. A `URLError` or a timeout
  means it cannot (firewall, wrong hostname, Emby not on the container's
  network). An `HTTPError` means something *did* answer, so the network is fine
  and the port or path is wrong.
- **Link-local addresses are always rejected**, as a safety measure:
  `169.254.x.x` (including the cloud instance-metadata address
  `169.254.169.254`) and `fe80::`, along with `0.0.0.0/8` and multicast, are
  refused in every mode. Under the default **Allow your home network
  (recommended)** mode, loopback (`localhost`, `127.0.0.1`, `::1`) and private
  LAN ranges (`10.x`, `172.16–31.x`, `192.168.x`) are allowed, because that is
  where home media servers live. Only **Public internet only** mode refuses
  them. The mode is the **Where backups can be sent** card on **Settings →
  Backup & Restore**.
- Connect/read timeouts are 5 s / 10 s: a misconfigured URL fails Test
  Connection promptly rather than hanging the UI.

## Token storage and privacy posture

The Emby API key is stored **in plaintext** in ECM's settings file
(`/config/settings.json` inside the container). This matches how ECM stores
every other integration credential (the Dispatcharr API key, SMTP password,
Plex token, Jellyfin key). ECM does **not** encrypt secrets at rest in this
release, and it does **not** transmit the key anywhere except to the Emby
server you configured.

Practical implications:

- Treat the ECM config volume as sensitive: anyone with read access to
  `/config/settings.json` (or a backup of it) can read the Emby key.
- The key is **never** returned to the browser by the Settings API and is
  **never** written to logs (logs record the Base URL, not the key).
- Rotating is cheap: delete the key in the Emby Dashboard, create a new one,
  paste it into ECM, Test Connection, Save.

## Troubleshooting

Test Connection is designed to show you the *actual* failure message inline
rather than a generic error. Common results:

| What you see | Likely cause | Fix |
|---|---|---|
| **"Authentication failed. Check the media server credentials."** | The API key was rejected (HTTP 401 or 403): wrong, revoked, or mistyped | Recreate the key in the Emby Dashboard and paste it again. |
| **"Media server is unreachable. Check the address and network."** | ECM container can't reach the Base URL | Verify reach with the `docker exec … python3` command above; check hostname/port and the container network. |
| **"Connection timed out. Check the media server and try again."** | No answer in time | Check that Emby is running and not overloaded. |
| **"TLS connection failed. Check the media server certificate."** | A TLS failure on an `https://` URL | Check the Emby server's certificate. |
| **"Invalid URL scheme — must be http or https"** | Base URL used `file://`, `ftp://`, etc. | Use an `http://` or `https://` URL. |
| **"Invalid base URL — no hostname provided"** | The URL has no host | Enter a full URL. |
| **"Invalid host — destination is not permitted by the outbound policy"** | The Base URL is, or resolved to, an address your outbound policy denies. Link-local (`169.254.x.x`) is denied in every mode. Loopback (`localhost`, `127.0.0.1`, `::1`) and private LAN ranges are denied *only* in "Public internet only" mode; the default LAN-friendly mode permits them. | Find the `[SETTINGS] Outbound host denied:` line in the server log; it gives the reason and the mode in effect (the address itself is masked in the log). If the mode is `public_only` and you meant to reach a LAN or loopback address, switch **Where backups can be sent** back to LAN-friendly under **Settings → Backup & Restore**. If it is `lan_friendly`, the address is link-local and is never permitted: use Emby's LAN IP, Docker service name, or public hostname. |
| **"Emby server address is refused by the outbound address policy, so no connection was made."** | The Base URL passed when it was saved, but when ECM looked it up to connect it resolved to an address the outbound policy denies. ECM checks every request, so a DNS answer that changes after the save is caught. | Check what the hostname resolves to from inside the container. The `[EMBY] ... refused before connecting` log line names the reason. See ["Invalid host" when saving a URL](../troubleshooting/common-issues.md) for the policy. |
| **"Emby server address could not be resolved, so no connection was made. Check the address and DNS."** | The hostname did not resolve when ECM tried to connect. A name that does not resolve can still be saved, but ECM never connects without a checked address. | Check the hostname and the container's DNS. |
| **"Media server returned an upstream error status."** | Emby answered with an error other than 401 or 403 | Check the Emby server logs; confirm Emby is healthy. |
| **"Media server returned a malformed response."** | The address answered, but not with a session list ECM can read | Check that the Base URL is your Emby server. |
| **"Connection test failed. Check server logs for details."** | Anything else | Look for `[SETTINGS-TEST]` and `[EMBY]` lines in the log. See [Read the Logs](../troubleshooting/read-the-logs.md). |
| Test passes, but **no usernames appear in Connected Clients** | Integration enabled but no Emby-mediated playback yet, or the channel names don't line up | Start playback through Emby; confirm the ECM channel name matches the Emby channel display name. Connected Clients updates within ~5 s (the session-cache TTL). |

If usernames still don't appear after successful playback, ECM emits a
rate-limited diagnostic line in its logs (prefix `[EMBY-RESOLVER]`) showing
exactly what each match tier compared and rejected. This is useful for support.

## See also

- [Integrations overview](index.md): all three media-server integrations
  side by side, plus the multi-viewer and same-IP limitations.
- [`docs/api.md`: Enhanced Stats § per-channel attribution fields](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md)
- [`docs/architecture.md`: User Attribution Pipeline](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/architecture.md)
