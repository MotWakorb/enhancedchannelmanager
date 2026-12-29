# Plex Integration

> This is the Plex-specific page. For the at-a-glance comparison of all three
> media-server integrations (Emby, Plex, Jellyfin), start at the
> [Integrations overview](index.md).

ECM polls your Plex Media Server's live-session feed (`GET /status/sessions`) and cross-references it against ECM's own bandwidth telemetry. When a viewer is watching an ECM-managed channel *through* Plex, ECM otherwise sees only the Plex server's address. This integration recovers the real Plex username so the Stats page attributes each session to the person actually watching, with a **via Plex** badge.

## Prerequisites

1. **A Plex Media Server you administer**, and its **server-local token** (see [Find your Plex token](#find-your-plex-token)).
2. **Network reach from the ECM container to the Plex server.** ECM makes an *outbound* connection to the base URL you configure. Plex does not need to reach ECM. See [Network requirements](#network-requirements).
3. **ECM admin access** when ECM authentication is enabled. Test Connection is admin-only, because it handles a secret.

## Find your Plex token

Use the **server-local** token, **not** your plex.tv account token. A server-local token is scoped to one Plex server. The account token has full plex.tv scope (server management, account changes), so it is a more sensitive credential than ECM needs.

The **How to find your Plex token** link under the **Plex token** field opens the same steps:

1. Open Plex Web in your browser, typically `http://<your-plex-host>:32400/web`.
2. Play any media item.
3. While it is playing, click the three-dot menu on the now-playing item and select **Get Info**.
4. In the info dialog, click **View XML**. A new browser tab opens showing the item's XML.
5. At the end of that tab's URL, find `X-Plex-Token=<long-string>`. The value after the `=` is your server-local token. Copy it.

A token you obtained from `https://plex.tv/users/sign_in.xml` or a similar endpoint is the account token. Do not use it. Plex's own article is [Finding an authentication token (X-Plex-Token)](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).

## Configure it in ECM Settings

1. In ECM: **Settings → Integrations**, in the **Plex Integration** section.
2. Tick **Enable Plex user attribution**. Unticking it stops the cross-reference but does not clear the stored values.
3. **Plex base URL**: the address of your Plex server as reachable *from the ECM container*, for example `http://plex.local:32400`.
4. **Plex token**: paste the server-local token.
5. Click **Test Connection**. A green *Connection successful* means ECM reached Plex and the token was accepted. See [Troubleshooting](#troubleshooting) for the failure messages.
6. Click **Save Settings**.

The badge in the section header reads **Configured** when the integration is enabled and a token is stored, and **Unconfigured** otherwise. Attribution begins on the next telemetry poll (within about 5 seconds). You do not need to restart ECM.

**Only the scheme, host and port of the base URL are kept.** When you save or test, ECM drops any path, query string or fragment you typed: `http://plex.example.com/plex` is stored as `http://plex.example.com`. A Plex server that is only reachable under a path of a reverse proxy therefore cannot be configured; use an address that reaches the server at its root.

### Re-saving without re-entering the token

If you change another setting and save without typing the token, ECM keeps the stored token. The settings page never shows it back to the browser; it only reports whether one is stored.

**Test Connection always needs the token typed.** With a stored token and an empty field, it reports *Re-enter the token to test the connection*. With no token stored it reports *Plex token is required*, and with no URL, *Base URL is required*.

**Changing the Plex base URL needs the token again.** ECM sends the stored token only to the address it was saved with. If you change the base URL, the page shows *The base URL changed, so enter the token again. ECM only sends the saved token to the saved server.* and will not save until you type the token in the same save. Clearing the base URL to turn the integration off needs no token. An API client that saves a changed URL without the token gets a 400 naming `plex_token`.

## What attribution looks like in Stats

Once Plex is enabled and Test Connection succeeds, the Stats page shows the Plex username with a **via Plex** badge instead of a bare address, and per-user watch time uses the Plex username. If a session cannot be matched to any Plex viewer, the row shows the address as before. Attribution never hides a session; it only enriches the ones it can identify. The [Integrations overview](index.md#what-you-see-when-its-working) describes the Stats views, and its [Known limitations](index.md#known-limitations) apply to Plex as they do to Emby and Jellyfin.

## How matching works

ECM caches the Plex session list for **5 seconds**, so enabling Plex adds at most about one `/status/sessions` request every 5 seconds however many channels or viewers are active. Concurrent lookups during a cache miss collapse into one request, and a brief Plex outage falls back to the last session list rather than blanking attribution.

For each active ECM session, ECM matches a Plex session by channel name first (Plex may show it as `"<number> | <name>"`), then by channel number, then by a fuzzy match on the stream name. The fuzzy tier is the loosest and is used only for sessions that come from the Plex server's own address.

**Live TV.** For Plex Live TV the session reports the program that is airing. When the session is flagged as live and the strict tiers do not match, ECM also reads your Plex DVR guide (`/livetv/dvrs` and the guide sections under it) and looks up the channel that carries that program now. That guide is cached for **30 seconds**. Usernames for Live TV viewers therefore depend on Plex having a DVR with a populated guide.

## Network requirements

- ECM initiates an **outbound** HTTP(S) connection from the ECM container to the base URL. Plex never initiates a connection to ECM.
- The base URL must be reachable from *inside* the ECM container, which is not always the same as from your desktop. To check, run this with your own base URL:

  ```bash
  docker exec ecm-ecm-1 python3 -c "import urllib.request; print(urllib.request.urlopen('<base_url>', timeout=5).read().decode())"
  ```

  The ECM image has no `curl` and no `wget`, so those answer `executable file not found`, which says nothing about Plex. A `URLError` or a timeout means the container cannot reach it. An `HTTPError` means something *did* answer, so the network is fine and the port, path or credentials are wrong.
- Connect and read timeouts are 5 s and 10 s, so a wrong address fails Test Connection promptly.

### Which addresses are allowed

ECM holds the base URL to the same outbound address policy as every other server it connects to, and checks it again on **every request**: it looks the hostname up, checks every address it gets under the mode in effect at that moment, and connects to the address it checked. The mode is the **Where backups can be sent** card on **Settings → Backup & Restore**, with **Allow your home network (recommended)** (the default) and **Public internet only**.

| Address | Allow your home network (recommended) | Public internet only |
|-|-|-|
| A public host | Allowed | Allowed |
| Private LAN (`10.x`, `172.16` to `172.31.x`, `192.168.x`), `100.64.0.0/10`, loopback (`localhost`, `127.0.0.1`, `::1`), IPv6 unique-local (`fc00::/7`) | Allowed | Refused |
| `0.0.0.0/8`, link-local (`169.254.x.x`, `fe80::`, including cloud metadata addresses), multicast, and the other cloud metadata addresses | Refused | Refused |

A hostname that cannot be resolved when you save can still be saved, so a Plex server that is switched off at that moment is not blocked. ECM refuses to connect to it later if it does not resolve then.

**Switching to Public internet only** is refused while an enabled Plex integration has an address on your local network. The error reads *Public internet only would block ECM from reaching Plex: its saved address is on your local network. Change that address first.*

## Trusted media networks

When Plex is reached through Docker or a reverse proxy, ECM may see the viewer's connection arrive from the proxy's address rather than the Plex server's. ECM does not use the source address to accept or reject an attribution. It uses it only to put the connections that look media-mediated first when it pairs Plex viewers to connections.

**Settings → Integrations → Trusted Media Networks** has one field, **Trusted media/proxy networks**: one CIDR or address per line, for example `172.16.0.0/24` or `172.16.0.19`. Local Docker bridge gateways are added automatically, so leave the field empty unless you need to override. A wrong list can change only the order in which ties are broken, never which user is named. Save with **Save Settings**.

## Token storage and privacy posture

The Plex token is stored in plaintext in ECM's settings file, like ECM's other integration credentials. It is never returned to the browser by the Settings API, and ECM sends it only to the Plex server you configured. Treat the ECM config volume, and any backup of it, as sensitive. To rotate, get a new token, paste it into ECM, test and save.

A standard backup does not carry the token. See [Credentials to re-enter](../backup-restore/restore-a-backup.md#credentials-to-re-enter): a restore that moves the Plex base URL clears the saved token and asks you to enter the **Plex token** again.

## Troubleshooting

**Test Connection** shows the failure inline. These are the messages, as ECM shows them:

| What you see | Likely cause | Fix |
|-|-|-|
| *Invalid URL scheme — must be http or https* | The base URL starts with something other than `http://` or `https://`. | Use an `http://` or `https://` URL. |
| *Invalid base URL — no hostname provided* | The URL has no host. | Enter a full URL. |
| *Invalid host — destination is not permitted by the outbound policy* | The address is, or resolves to, one the policy refuses. | Check the mode and the table above. The server log has a `[SETTINGS] Outbound host denied:` line with the reason and the mode, with the address masked. Saving shows the same text as `Invalid Plex base URL: Invalid host — destination is not permitted by the outbound policy`. |
| *Plex server address is refused by the outbound address policy, so no connection was made.* | The URL passed, but when ECM looked the name up to connect it resolved to a refused address. | Check what the hostname resolves to from inside the container. The `[PLEX] ... refused before connecting` log line names the reason. |
| *Plex server address could not be resolved, so no connection was made. Check the address and DNS.* | The name did not resolve. | Check the hostname and the container's DNS. |
| *Authentication failed. Check the media server credentials.* | The token was rejected (HTTP 401 or 403). | Get the server-local token again and paste it. |
| *Media server is unreachable. Check the address and network.* | The connection failed. | Check the address, port and container network. |
| *Connection timed out. Check the media server and try again.* | No answer in time. | Check that Plex is running and not overloaded. |
| *TLS connection failed. Check the media server certificate.* | A TLS failure on an `https://` URL. | Check the Plex server's certificate. |
| *Media server returned an upstream error status.* | Plex answered with an error other than 401 or 403. | Check the Plex server logs. |
| *Media server returned a malformed response.* | The address answered, but not with a session list ECM can read. | Check that the base URL is your Plex server. |
| *Connection test failed. Check server logs for details.* | Anything else. | Look for `[SETTINGS-TEST]` and `[PLEX]` lines in the log. See [Read the Logs](../troubleshooting/read-the-logs.md). |

If Test Connection passes but **no usernames appear**, confirm that someone is playing through Plex, that the ECM channel name matches the channel name Plex shows, and, for Live TV, that the Plex DVR guide is populated.

## See also

- [Integrations overview](index.md)
- [Emby Integration](emby.md) and [Jellyfin Integration](jellyfin.md)
- ["Invalid host" when saving a URL](../troubleshooting/common-issues.md#invalid-host-when-saving-a-url)
