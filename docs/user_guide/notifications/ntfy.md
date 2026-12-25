# Send Alerts to ntfy

An **ntfy** destination publishes every alert ECM raises to a topic on [ntfy.sh](https://ntfy.sh) or on an ntfy server you run yourself. Use it when you want alerts as push notifications on a phone or desktop.

An ntfy destination is an alert method like Discord or Telegram: it has its own **Severities** and **Alert categories**, and you can add as many as you need. This page covers the ntfy-specific parts: adding a target, which server addresses ECM will and will not publish to, and what a refusal looks like. For how alerts are routed in general, see the [Notifications overview](index.md).

## Add an ntfy target

1. Go to **Settings → Notification Settings → Alert Methods**.
2. In the **Add ntfy target** form below the section header, enter a **Name**, for example `Phone`.
3. Enter the **Server URL**. Use `https://ntfy.sh` for the public service, or the base `http://` or `https://` URL of your own server. A path is allowed, for a server behind a reverse proxy sub-path.
4. Enter the **Topic**: 1 to 64 letters, numbers, hyphens or underscores.
5. Optional: enter an **Access token (optional)** if the server or topic needs bearer authentication. A token needs an `https://` Server URL.
6. Click **Add ntfy target**. A *"ntfy target created"* toast confirms it.
7. Click the send icon on the new row to publish a test notification.

A new ntfy target is enabled for success, warning and error alerts; info is off. Change that, and the alert categories, with the row's **Edit** button. **Edit** changes the name, the enabled setting, the severities and the categories. It does not change the server URL, topic or token: to point a target at a different server, delete it and add it again. The list shows the topic and token as `********` after saving.

ntfy has no per-task toggle. After a scheduled task's master and severity gates pass, every enabled ntfy target is considered, and then applies its own severity and category filters.

**Verifying it works:** the test notification arrives on your topic with the title *Connection Test*, and the toast reads *"Test notification sent successfully"*. A failed test reads *"Failed to send test notification; check the server URL, topic, token, and server availability"*. That one message covers every failure, including a refused address, so for the reason read the log (see [What a refusal looks like](#what-a-refusal-looks-like)).

## Which server addresses are allowed

ECM holds the ntfy server URL to the same outbound address policy as a generic webhook, Emby, Plex and Jellyfin. The policy depends on one setting: **Settings → Backup & Restore → Where backups can be sent**. Despite its name, that card also decides which addresses ECM may connect to for ntfy. It has two choices, **Allow your home network (recommended)** (the default) and **Public internet only**.

| Server address | Allow your home network (recommended) | Public internet only |
|-|-|-|
| A public host, such as `ntfy.sh` | Allowed | Allowed |
| A private LAN address (`10.x`, `172.16` to `172.31.x`, `192.168.x`) | Allowed | Refused |
| A shared address from `100.64.0.0/10`, as Tailscale uses | Allowed | Refused |
| Loopback (`localhost`, `127.0.0.1`, `::1`) | Allowed | Refused |
| An IPv6 unique-local address (`fc00::/7`, the `fd00::` addresses of a Docker network with IPv6) | Allowed | Refused |
| The `0.0.0.0/8` range and `::` | Refused | Refused |
| Link-local (`169.254.x.x`, `fe80::`), which includes cloud metadata endpoints such as `169.254.169.254` | Refused | Refused |
| Multicast | Refused | Refused |
| Other cloud metadata addresses: `100.100.100.200`, `168.63.129.16`, `192.0.0.192`, and the IPv6 metadata addresses inside the unique-local range | Refused | Refused |

Rows that say **Refused** in both columns are refused whatever you choose; no setting changes that.

Other rules that apply to the same check:

- **A hostname is checked by every address it resolves to.** If any one of them is refused, the whole server is refused.
- **Only `http` and `https` are accepted.** The URL must have a host and must not carry credentials, a query string or a fragment.
- **The address is checked again on every publish.** ECM looks the hostname up, checks the result under the mode in effect at that moment, and connects to the address it checked. A target saved before the policy existed, restored from a backup, or whose hostname later starts answering with a refused address never reaches that address.
- **Redirects are never followed.** A server that answers with a redirect counts as a failed delivery. Only an HTTP `200` answer counts as delivered. The whole publish has a 10 second limit.

Changing **Where backups can be sent** to **Public internet only** is not blocked by an ntfy target on your local network. ECM checks only Dispatcharr and the enabled Emby, Plex and Jellyfin servers when you switch. After the switch, publishing to an ntfy server at a local address is refused. See ["Invalid host" when saving a URL](../troubleshooting/common-issues.md#invalid-host-when-saving-a-url) for the same policy as it applies to the other servers.

## What a refusal looks like

**When you add the target.** The form is not saved, and the error toast shows one of these:

| Message | Meaning |
|-|-|
| *The ntfy server URL is refused by the outbound address policy; the ECM log has the reason* | The Server URL is, or resolves to, an address the policy refuses. |
| *The ntfy server host could not be resolved; check the server URL* | The hostname did not resolve. Unlike Emby, an ntfy server that does not resolve is not saved. |
| *Enter a valid absolute HTTP(S) server URL.* | The Server URL is not an absolute URL. The form checks this before it contacts ECM. |
| *Enter an HTTP(S) server URL without credentials, query, or fragment.* | The Server URL uses a scheme other than `http` or `https`, or it carries credentials, a query string or a fragment. |
| *Topic must contain 1-64 letters, numbers, hyphens, or underscores.* | The Topic is outside the allowed characters. |
| *Access tokens require an HTTPS ntfy server URL.* | You entered an Access token with an `http://` Server URL. |

The refusal text is fixed. It does not name the address, because the address is not shown in the toast. The ECM log has a line starting `[ALERTS-NTFY] ntfy server refused by the outbound policy:` with the reason.

**When an alert is sent.** An alert that is refused at publish time does not appear in the interface. Neither does a failed test send, which shows only the general failure message above. The ECM log has this line, with your target's name:

```
[ALERTS-NTFY] Method <name>: server refused by the outbound address policy
```

Other publish failures have their own log lines: `timed out`, `could not connect`, and `failed with HTTP status <number>`. See [Read the Logs](../troubleshooting/read-the-logs.md).

**When you restore a backup.** A backup restore that includes an ntfy target whose server URL is refused skips that target and says so in the restore summary. See [Alert methods reported as "Destination refused"](../backup-restore/restore-a-backup.md#alert-methods-reported-as-destination-refused).

## If your own server is refused

1. Read the log line named above to see the reason.
2. If the server is on your home network and **Where backups can be sent** is set to **Public internet only**, set it back to **Allow your home network (recommended)** and click **Save Settings**. Or publish to a public address instead.
3. If the address is link-local, multicast or one of the metadata addresses in the table, it is refused in every mode. Use the server's LAN address, a Docker service name or a public hostname.
4. Add the target again, then use the send icon to test it.

## See also

- [Notifications overview](index.md): how alerts are routed, and the ntfy target form in context.
- [Route Alerts to the Right Channel](alert-routing-patterns.md)
- [Send Alerts to Any Tool with a Generic Webhook](generic-webhook.md): the same outbound address policy for webhook URLs.
