# Jellyfin Integration

> This is the Jellyfin-specific page. For the at-a-glance comparison of all
> three media-server integrations (Emby, Plex, Jellyfin), start at the
> [Integrations overview](index.md).

ECM polls your Jellyfin server's live-session feed (`GET /Sessions`) and cross-references it against ECM's own bandwidth telemetry. When a viewer is watching an ECM-managed channel *through* Jellyfin, ECM otherwise sees only the Jellyfin server's address. This integration recovers the real Jellyfin username so the Stats page attributes each session to the person actually watching, with a **via Jellyfin** badge.

## Prerequisites

1. **A Jellyfin server you administer.** You need Dashboard access to create an API key.
2. **Network reach from the ECM container to the Jellyfin server.** ECM makes an *outbound* connection to the base URL you configure. Jellyfin does not need to reach ECM. See [Network requirements](#network-requirements).
3. **ECM admin access** when ECM authentication is enabled. Test Connection is admin-only, because it handles a secret.

## How to get a Jellyfin API key

1. Open the **Jellyfin Dashboard**.
2. Go to **API Keys**.
3. Click **New API Key**.
4. Give it a recognizable name, for example `ECM attribution`, so it is identifiable in Jellyfin's audit log.
5. Copy the generated key.

This is a server-issued API key, not a user password. ECM uses it only to read the `/Sessions` list, and sends it as an `Authorization: MediaBrowser Token="<key>"` header. To revoke ECM's access, delete the key from the same Dashboard screen; attribution simply stops.

## Configure it in ECM Settings

1. In ECM: **Settings → Integrations**, in the **Jellyfin Integration** section.
2. Tick **Enable Jellyfin user attribution**. Unticking it stops the cross-reference but does not clear the stored values.
3. **Jellyfin base URL**: the address of your Jellyfin server as reachable *from the ECM container*, for example `http://jellyfin.local:8096`.
4. **Jellyfin API key**: paste the key from the Dashboard.
5. Click **Test Connection**. A green *Connection successful* means ECM reached Jellyfin and the key was accepted. See [Troubleshooting](#troubleshooting) for the failure messages.
6. Click **Save Settings**.

The badge in the section header reads **Configured** when the integration is enabled and a key is stored, and **Unconfigured** otherwise. Attribution begins on the next telemetry poll (within about 5 seconds). You do not need to restart ECM.

**Only the scheme, host and port of the base URL are kept.** When you save or test, ECM drops any path, query string or fragment you typed: `http://jf.example.com/jellyfin` is stored as `http://jf.example.com`. A Jellyfin server that is only reachable under a path of a reverse proxy therefore cannot be configured; use an address that reaches the server at its root.

### Re-saving without re-entering the key

If you change another setting and save without typing the key, ECM keeps the stored key. The settings page never shows it back to the browser; it only reports whether one is stored.

**Test Connection always needs the key typed.** With a stored key and an empty field, it reports *Re-enter the API key to test the connection*. With no key stored it reports *API key is required*, and with no URL, *Base URL is required*.

**Changing the Jellyfin base URL needs the key again.** ECM sends the stored key only to the address it was saved with. If you change the base URL, the page shows *The base URL changed, so enter the API key again. ECM only sends the saved key to the saved server.* and will not save until you type the key in the same save. Clearing the base URL to turn the integration off needs no key. An API client that saves a changed URL without the key gets a 400 naming `jellyfin_api_key`.

## What attribution looks like in Stats

Once Jellyfin is enabled and Test Connection succeeds, the Stats page shows the Jellyfin username with a **via Jellyfin** badge instead of a bare address, and per-user watch time uses the Jellyfin username. If a session cannot be matched to any Jellyfin viewer, the row shows the address as before. Attribution never hides a session; it only enriches the ones it can identify. The [Integrations overview](index.md#what-you-see-when-its-working) describes the Stats views, and its [Known limitations](index.md#known-limitations) apply to Jellyfin as they do to Emby and Plex.

## How matching works

ECM caches the Jellyfin session list for **5 seconds**, so enabling Jellyfin adds at most about one `/Sessions` request every 5 seconds however many channels or viewers are active. Concurrent lookups during a cache miss collapse into one request, and a brief Jellyfin outage falls back to the last session list rather than blanking attribution.

For each active ECM session, ECM matches a Jellyfin session by channel name first, then by channel number, then by a fuzzy match on the stream name. Jellyfin often reports the channel name without a number prefix (`ESPN` rather than `408 | ESPN`); ECM accepts both. The fuzzy tier is the loosest and is used only for sessions that come from the Jellyfin server's own address.

## Network requirements

- ECM initiates an **outbound** HTTP(S) connection from the ECM container to the base URL. Jellyfin never initiates a connection to ECM.
- The base URL must be reachable from *inside* the ECM container, which is not always the same as from your desktop. To check, run this with your own base URL:

  ```bash
  docker exec ecm-ecm-1 python3 -c "import urllib.request; print(urllib.request.urlopen('<base_url>', timeout=5).read().decode())"
  ```

  The ECM image has no `curl` and no `wget`, so those answer `executable file not found`, which says nothing about Jellyfin. A `URLError` or a timeout means the container cannot reach it. An `HTTPError` means something *did* answer, so the network is fine and the port, path or credentials are wrong.
- Connect and read timeouts are 5 s and 10 s, so a wrong address fails Test Connection promptly.

### Which addresses are allowed

ECM holds the base URL to the same outbound address policy as every other server it connects to, and checks it again on **every request**: it looks the hostname up, checks every address it gets under the mode in effect at that moment, and connects to the address it checked. The mode is the **Where backups can be sent** card on **Settings → Backup & Restore**, with **Allow your home network (recommended)** (the default) and **Public internet only**.

| Address | Allow your home network (recommended) | Public internet only |
|-|-|-|
| A public host | Allowed | Allowed |
| Private LAN (`10.x`, `172.16` to `172.31.x`, `192.168.x`), `100.64.0.0/10`, loopback (`localhost`, `127.0.0.1`, `::1`), IPv6 unique-local (`fc00::/7`) | Allowed | Refused |
| `0.0.0.0/8`, link-local (`169.254.x.x`, `fe80::`, including cloud metadata addresses), multicast, and the other cloud metadata addresses | Refused | Refused |

A hostname that cannot be resolved when you save can still be saved, so a Jellyfin server that is switched off at that moment is not blocked. ECM refuses to connect to it later if it does not resolve then.

**Switching to Public internet only** is refused while an enabled Jellyfin integration has an address on your local network. The error reads *Public internet only would block ECM from reaching Jellyfin: its saved address is on your local network. Change that address first.*

## Trusted media networks

When Jellyfin is reached through Docker or a reverse proxy, ECM may see the viewer's connection arrive from the proxy's address rather than the Jellyfin server's. ECM does not use the source address to accept or reject an attribution. It uses it only to put the connections that look media-mediated first when it pairs Jellyfin viewers to connections.

**Settings → Integrations → Trusted Media Networks** has one field, **Trusted media/proxy networks**: one CIDR or address per line, for example `172.16.0.0/24` or `172.16.0.19`. Local Docker bridge gateways are added automatically, so leave the field empty unless you need to override. A wrong list can change only the order in which ties are broken, never which user is named. Save with **Save Settings**.

## Key storage and privacy posture

The Jellyfin API key is stored in plaintext in ECM's settings file, like ECM's other integration credentials. It is never returned to the browser by the Settings API, and ECM sends it only to the Jellyfin server you configured. Treat the ECM config volume, and any backup of it, as sensitive. To rotate, create a new key, paste it into ECM, test and save, then delete the old key in Jellyfin.

A standard backup does not carry the key. See [Credentials to re-enter](../backup-restore/restore-a-backup.md#credentials-to-re-enter): a restore that moves the Jellyfin base URL clears the saved key and asks you to enter the **Jellyfin API key** again.

## Troubleshooting

**Test Connection** shows the failure inline. These are the messages, as ECM shows them:

| What you see | Likely cause | Fix |
|-|-|-|
| *Invalid URL scheme — must be http or https* | The base URL starts with something other than `http://` or `https://`. | Use an `http://` or `https://` URL. |
| *Invalid base URL — no hostname provided* | The URL has no host. | Enter a full URL. |
| *Invalid host — destination is not permitted by the outbound policy* | The address is, or resolves to, one the policy refuses. | Check the mode and the table above. The server log has a `[SETTINGS] Outbound host denied:` line with the reason and the mode, with the address masked. Saving shows the same text as `Invalid Jellyfin base URL: Invalid host — destination is not permitted by the outbound policy`. |
| *Jellyfin server address is refused by the outbound address policy, so no connection was made.* | The URL passed, but when ECM looked the name up to connect it resolved to a refused address. | Check what the hostname resolves to from inside the container. The `[JELLYFIN] ... refused before connecting` log line names the reason. |
| *Jellyfin server address could not be resolved, so no connection was made. Check the address and DNS.* | The name did not resolve. | Check the hostname and the container's DNS. |
| *Authentication failed. Check the media server credentials.* | The key was rejected (HTTP 401 or 403). | Create a new key in the Jellyfin Dashboard and paste it. |
| *Media server is unreachable. Check the address and network.* | The connection failed. | Check the address, port and container network. |
| *Connection timed out. Check the media server and try again.* | No answer in time. | Check that Jellyfin is running and not overloaded. |
| *TLS connection failed. Check the media server certificate.* | A TLS failure on an `https://` URL. | Check the Jellyfin server's certificate. |
| *Media server returned an upstream error status.* | Jellyfin answered with an error other than 401 or 403. | Check the Jellyfin server logs. |
| *Media server returned a malformed response.* | The address answered, but not with a session list ECM can read. | Check that the base URL is your Jellyfin server. |
| *Connection test failed. Check server logs for details.* | Anything else. | Look for `[SETTINGS-TEST]` and `[JELLYFIN]` lines in the log. See [Read the Logs](../troubleshooting/read-the-logs.md). |

If Test Connection passes but **no usernames appear**, confirm that someone is playing through Jellyfin and that the ECM channel name matches the channel name Jellyfin shows.

## See also

- [Integrations overview](index.md)
- [Emby Integration](emby.md) and [Plex Integration](plex.md)
- ["Invalid host" when saving a URL](../troubleshooting/common-issues.md#invalid-host-when-saving-a-url)
