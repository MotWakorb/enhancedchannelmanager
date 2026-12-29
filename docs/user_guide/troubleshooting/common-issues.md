# Common Issues

Start here when something in ECM stops behaving. Each section below gives you
the symptom, the first things to check, and where to go if the quick checks
don't resolve it.

Everything quoted here is a string ECM actually produces. If you see a message
that isn't in this guide, read it literally: ECM's error text names the field
or the subsystem that refused, and that is usually enough to pick the right
section.

## The container won't start

ECM runs a set of preflight checks before it starts listening. On a healthy
start, the last preflight line is:

```
All preflight checks passed!
```

Each individual check prints a `✓` on success. A check that fails prints a `✗`
and the container **exits without starting**. Read the last twenty lines before
the exit to see which check failed:

```bash
docker logs --tail 40 ecm-ecm-1
```

For a step-by-step walk through each failure, see
[The Container Won't Start](container-wont-start.md).

The checks cover user/group identity, the Python environment, the config
directory (exists and is writable), the frontend build, port availability, and
whether the application module imports.

One preflight result is **advisory** and does not stop startup: the
config-persistence check. If `/config` is not on a mounted volume, ECM warns
but starts anyway, and everything you configure is destroyed the next time the
container is recreated. See
[Install ECM](../getting-started/installation.md#give-ecm-a-place-to-keep-its-data)
for the fix. A healthy instance logs:

```
✓ Config directory /config is on a mounted volume (data persists across recreates)
```

### "Required Python packages missing" or "Python 3 not found"

These mean the container started a Python other than ECM's own. ECM's
packages live in the image's virtualenv at `/opt/venv`. Under the `✗` line,
preflight prints what it found, then one `! Fix:` line:

```
✗ Required Python packages missing from /usr/bin/python3
  ECM started the wrong Python, or could not start one. What it found:
    resolved python : /usr/bin/python3
    resolved uvicorn: /opt/venv/bin/uvicorn
    sys.prefix      : /usr (ECM's own Python reports /opt/venv; anything else is the wrong one)
    PATH            : /usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
    /opt/venv/bin/python: present
! Fix: ECM's packages live in the image virtualenv at /opt/venv, and this container's settings hide it.
```

The usual cause is a `PATH` value copied from an older container by a
Portainer, Unraid or Watchtower update. Remove `PATH` from the container's
environment variables (or from `environment:` in compose), and remove any
volume mounted over `/opt/venv`, then recreate the container.

### "Carried over from an older ECM container"

These two warnings are advisory, and the container still starts:

```
! This container's environment was carried over from an older ECM container.
! PATH in this container's environment does not include /opt/venv/bin. ECM added it for this run.
```

An update in Portainer, Unraid or Watchtower can copy the old container's
environment variables, including values the old image set, onto the new
image. The first warning means `ECM_VERSION` names a different version than
the code that is running, so `/api/health` and the logs report the wrong
version. The second means an old `PATH` was copied in. Remove `ECM_VERSION`,
`GIT_COMMIT`, `RELEASE_CHANNEL` and `PATH` from the container's environment
variables (or from `environment:` in compose), then recreate the container.
The image supplies the right values.

## ECM can't reach Dispatcharr

The fastest check is the readiness endpoint, which needs no credentials:

```bash
curl http://<host>:6100/api/health/ready
```

Look at `checks.dispatcharr`. It reports one of three statuses:

| `status` | `detail` looks like | What it means |
|-|-|-|
| `ok` | `reachable (HTTP 200)` | ECM got an HTTP response from Dispatcharr's base URL. |
| `skipped` | `not configured` | No Dispatcharr URL is saved yet. This is a valid first-run state, not a failure. |
| `fail` | `timeout after 3.0s`, `refused before connecting`, or an exception class name such as `ConnectError` | ECM could not get a response. `refused before connecting` means ECM refused to connect because the Dispatcharr hostname resolved to an address the outbound policy denies, or did not resolve; see ["Invalid host" when saving a URL](#invalid-host-when-saving-a-url). |

The whole endpoint returns **503** when any required check fails, and `200`
when everything is `ok` or `skipped`. The Dispatcharr result is cached for 30
seconds, so a fix will not show up on the very next poll.

In the UI the same failure shows up indirectly: channels and streams fail to
load or populate across the workspace. ECM has settings but nothing to manage.
There is **no dedicated "Dispatcharr is down" banner**, so do not wait for one.

To retest the connection interactively, go to **Settings → General**, open the
**Dispatcharr Connection** card, and choose **Edit**. That opens the
**Dispatcharr Connection Settings** dialog, whose **Test Connection** button
runs a live probe. **Save** stays disabled until the test succeeds, so you
cannot store a connection you have not proved.

The messages that button can return, verbatim:

| Message | What it means | What to do |
|-|-|-|
| `Connection successful` | Dispatcharr answered and accepted the credentials. | Save. |
| `Could not connect to server` | No HTTP response at all. | Check the URL, the port, and that Dispatcharr is running. |
| `Connection timed out` | Dispatcharr accepted the TCP connection but did not answer in time. | Check whether Dispatcharr itself is healthy or under load. |
| `Invalid API key` | The API key was rejected. | Regenerate the key in Dispatcharr and paste it again. |
| `Authentication failed: 403` (the number is the HTTP status Dispatcharr returned) | Dispatcharr answered but refused the credentials. | Re-check the username and password, or switch to API key auth. |
| `Dispatcharr is rate-limiting login (3/min per IP). Wait a minute or switch to API key auth.` | You have tested password auth too many times in a row. | Wait a minute, or switch the auth method to API key, which is not rate-limited this way. |
| `Dispatcharr rejected this server by network policy` | Dispatcharr's own outbound policy refused. | This is a Dispatcharr-side setting, not an ECM one. |
| `Dispatcharr server address is refused by the outbound address policy, so no connection was made.` | The URL passed the save-time check, but when ECM looked the hostname up to connect it resolved to an address ECM's outbound policy denies. | Check what the hostname resolves to from inside the container. See ["Invalid host" when saving a URL](#invalid-host-when-saving-a-url). |
| `Dispatcharr server address could not be resolved, so no connection was made. Check the address and DNS.` | The hostname did not resolve when ECM tried to connect, or the DNS server did not answer within the connection timeout. | Check the hostname and the container's DNS. |

## "Invalid host" when saving a URL

ECM validates every outbound base URL it stores: the Dispatcharr URL and the
Emby, Plex, and Jellyfin base URLs. If the host is refused, the save fails with
a 400 and this message:

```
Invalid Dispatcharr URL: Invalid host — destination is not permitted by the outbound policy
```

The field name at the front changes with the setting (`Invalid Emby base URL:`,
`Invalid Plex base URL:`, `Invalid Jellyfin base URL:`). The **Test Connection**
button returns the same text without the field prefix:

```
Invalid host — destination is not permitted by the outbound policy
```

The message is the same for every refused host. It does not name the address
or the mode. The reason and the mode in effect are in the server log, on a line
starting `[SETTINGS] Outbound host denied:` (addresses in that line are masked
as `[REDACTED_IP]`).

Two things about this policy are worth knowing before you start changing
settings:

- **Loopback, private LAN, RFC 6598 shared, and IPv6 unique-local addresses
  are allowed by default.**
  `http://localhost:9191`, `http://127.0.0.1:9191`, and RFC1918 addresses such
  as `192.168.1.50`, plus shared carrier/VPN addresses from `100.64.0.0/10`
  and IPv6 unique-local addresses from `fc00::/7` (the `fd00::` addresses a
  Docker network with IPv6 turned on gives its containers),
  are accepted under the shipped mode, which is called
  `lan_friendly`. IPv6 unique-local counts as your home network, so a
  container name that answers with both a `172.x` and an `fd00::` address
  works. If you have read older documentation claiming loopback is
  always rejected, that documentation is stale: it described a bug that was
  fixed under
  [GitHub issue #754](https://github.com/MotWakorb/enhancedchannelmanager/issues/754).
- **Some addresses are refused in every mode, and no setting will change that.**
  Link-local (`169.254.x.x` and `fe80::`, which include cloud metadata
  endpoints), multicast, and `0.0.0.0/8` are denied
  unconditionally, as are schemes other than `http` and `https`, three
  cloud host-service addresses outside those ranges: `100.100.100.200`
  (Alibaba Cloud), `168.63.129.16` (Azure) and `192.0.0.192` (Oracle
  Cloud), and the IPv6 cloud metadata addresses inside the unique-local
  range (all of AWS's `fd00:ec2::/32`, `fd20:ce::254`, `fd00:42::42`,
  `fd00:c1::a9fe:a9fe`). The rest of `100.64.0.0/10`, Tailscale's
  `100.100.100.100` included, and the rest of `fc00::/7` follow the setting.

The one operator-facing knob is on **Settings → Backup & Restore**, in the
**Where backups can be sent** card. It has exactly two choices:

![The Where backups can be sent card on the Backup and Restore settings page, showing the two radio options: Allow your home network (recommended), which is selected, and Public internet only.](../../images/user_guide/troubleshooting/1-where-backups-can-be-sent.png)

Leave it on **Allow your home network (recommended)** unless you deliberately
want ECM to refuse every address on your own network. Switching to **Public
internet only** is what makes a loopback, LAN, `100.64.0.0/10` peer, or IPv6
unique-local URL start failing.

The same setting decides which addresses ECM may connect to for Dispatcharr,
Emby, Plex, and Jellyfin, not just backups. So ECM refuses to switch to
**Public internet only** while a server it uses is saved with an address on
your local network, and saves nothing:

```
Public internet only would block ECM from reaching Dispatcharr and Emby: their saved addresses are on your local network. Change those addresses first.
```

Only Dispatcharr, the enabled Emby, Plex, and Jellyfin integrations, and the
SMTP server (once email is set up under Settings > Email Settings) are
checked. The SMTP server counts because ECM checks it before every email,
password reset emails included. A saved hostname that does not resolve at that moment does not block
the change, because ECM cannot tell what it will answer later; if it later
resolves to a local address, those requests are refused and report it.

One deliberate exception on the settings path: a host that cannot be **resolved**
at all is not treated as a policy denial. A LAN media server that happens to be
powered off stays saveable.

The save is not the only check. Every request ECM makes to Dispatcharr, Emby,
Plex, or Jellyfin looks the hostname up again, checks every address it gets under the
mode in effect at that moment, and connects to the address it checked. A name
that later starts answering with a refused address (DNS rebinding), or that
cannot be resolved when ECM connects, is refused before any connection is
made. Test Connection and the logs then report one of these, naming the server:

```
Dispatcharr server address is refused by the outbound address policy, so no connection was made.
Emby server address is refused by the outbound address policy, so no connection was made.
Emby server address could not be resolved, so no connection was made. Check the address and DNS.
```

The log line carries the reason (prefix `[DISPATCHARR]`, `[EMBY]`, `[PLEX]`,
or `[JELLYFIN]`, text `refused before connecting`). Changing **Where backups
can be sent** applies to the next request; no restart is needed. This covers
Dispatcharr logins (when ECM users sign in with Dispatcharr accounts) and the
live-stats WebSocket too.

The same check applies when ECM reads an M3U playlist or an EPG file itself:
stream metadata for an M3U account, the LCN lookup, and the guide migration
preview. Each redirect the provider answers with is checked too, up to five.
ECM refuses a redirect from `https` to `http`, a redirect from a provider on
the internet to an address on your local network (whichever choice is set),
and a redirect to anything that is not an http or https address. ECM also
stops reading a source past a size cap: 200 MB for an M3U playlist, and for
an EPG file 25 MB of channel list (30 MB once unpacked; ECM reads only the
channel list, not the programmes). The error names the account or source:

```
Failed to fetch M3U file: The address of M3U account 'Provider', or an address it redirected to, is refused by the outbound address policy, so no connection was made.
The address of EPG source 'Guide', or of an address it redirected to, could not be resolved, so no connection was made. Check the address and DNS.
M3U account 'Provider' redirected more than 5 times, so ECM stopped following it.
M3U account 'Provider' redirected from https to http, which the outbound address policy refuses, so no connection was made.
M3U account 'Provider' redirected to a local network address from a public one, which ECM refuses, so no connection was made.
M3U account 'Provider' sent more than 200 MB, so ECM stopped reading it.
The channel header of EPG source 'Guide' inflates to more than 30 MB, so ECM stopped reading it.
```

These reads connect to the address ECM checked, so the `HTTP_PROXY` and
`HTTPS_PROXY` environment variables do not apply to them either. An Xtream
Codes username or password with `&`, `#` or other special characters now
works for stream metadata.

Stream previews and probes add one more rule, whichever choice is set: a
stream on an address on your local network is refused when its M3U account's
server is on the internet. A local cache of an internet provider (split DNS)
is refused by design. An account whose server is on your network, an uploaded
M3U file and a custom stream are not affected. See
[Preview Streams and Channels](../channels-streams/stream-preview.md#preview-a-single-stream-before-you-assign-it)
for the messages and what to do.

Unlike Dispatcharr and the media servers, an M3U account or EPG source on your
local network does not stop the switch to **Public internet only**. After the
switch ECM can no longer read it for these features. Dispatcharr's own M3U and
EPG refreshes are not affected, because Dispatcharr makes those connections.
If the https to http message appears, the provider's https address sends ECM
to a plain-http one; use the address it redirects to, or ask the provider for
an https one.

Because ECM connects to the address it checked, the HTTP proxy environment
variables (`HTTP_PROXY`, `HTTPS_PROXY`) do not apply to Dispatcharr, Emby,
Plex, or Jellyfin requests. The URL has to be reachable from the container
directly.

## A Dispatcharr login fails or lands on a second account

Before v0.16.0-0037 ECM recorded a Dispatcharr user as `dispatcharr:<username>`
instead of by Dispatcharr's user number, so later releases did not recognise
those accounts: the login failed, or it created a second, non-admin account.

ECM now moves such an account to the user number the next time its owner signs
in with Dispatcharr, keeping its roles. At startup it logs every account still
waiting (prefix `[AUTH]`, text `hold the legacy Dispatcharr id`).

If one Dispatcharr user already has two ECM accounts, ECM changes neither and
logs a warning naming both (text `has two ECM accounts`). An admin decides
which account to keep: give it the roles it needs, then delete the other in
**Settings → User Management** (see [User Management](../settings/user-management.md)). If the account you keep is the legacy one, delete the
other first; the owner's next Dispatcharr login then moves the legacy account
to the user number. A login that would need a new account while another ECM
account already uses that Dispatcharr name is refused with "Another ECM
account is already linked to this Dispatcharr user name".

## Requests fail in bursts behind a reverse proxy

**Symptom:** a UI action fails, hangs, or applies only partly, and the logs
carry repeated lines reading `Exceeded concurrency limit.` The behaviour
reproduces behind your reverse proxy and does not reproduce when you drive the
same action directly against ECM's port.

```bash
docker logs ecm-ecm-1 2>&1 | grep "Exceeded concurrency limit"
```

That line comes from uvicorn, not from ECM, so grep for it literally. It means
a burst of requests exceeded `ECM_LIMIT_CONCURRENCY` (default 100) in a single
instant, and everything past the limit was refused with a 503.

The reason it only shows up behind a proxy is about **connection multiplexing**,
not about anything being broken:

- A browser talking HTTP/1.1 straight to ECM caps itself at roughly six
  connections per origin. A large burst queues up in the browser and trickles
  in, so it rarely reaches ECM's limit. The browser is doing throttling ECM
  never has to do.
- A reverse proxy speaking HTTP/2 to the browser (nginx, Caddy, Traefik, or
  similar) multiplexes many requests over one TCP connection with no per-origin
  cap. The same burst arrives at ECM all at once.

Running ECM behind an HTTP/2 proxy is a normal, supported deployment. Do **not**
"fix" this by disabling HTTP/2 or removing the proxy: that only reinstates the
browser's incidental six-connection throttle as a workaround, and a large enough
burst will exceed the limit over HTTP/1.1 too.

The right first question is whether the burst size scales with your data. If a
single UI action fires one request per rule, per channel, or per stream, that is
an ECM bug to report (it should be using a bulk endpoint), not a limit to tune
around. That is exactly what
[GitHub issue #755](https://github.com/MotWakorb/enhancedchannelmanager/issues/755)
was. If the burst is a genuine one-off spike, raising `ECM_LIMIT_CONCURRENCY` is
the appropriate response. The full triage lives in the
[request-timeout runbook](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/runbooks/request-timeout.md) in the ECM
repository.

## The Channel Pipeline isn't creating channels

Work through these in order. The first three cost seconds and account for most
reports.

1. **Is the pipeline suspended?** Open **Channel Pipeline**. If a banner reads
   `Channel pipeline suspended` or `Run-on-refresh is disabled`, automatic runs
   after an M3U refresh are switched off. See
   [UI banners and warnings](ui-banners-and-warnings.md#channel-pipeline-suspended)
   for what each variant means and how to clear it. Manual **Run** is
   unaffected either way, so a manual run that works while refresh-triggered
   runs do nothing is a strong signal you are in this state.
2. **Is the scheduled task enabled?** If a banner reads
   `Run-on-refresh rules will never fire`, your rules are marked to run on M3U
   refresh but the Channel Pipeline scheduled task is not enabled, so nothing
   triggers them. The banner carries an **Enable the task** action.
3. **Is the rule enabled, and does it match anything?** The rules list shows a
   status and a match count per rule. A rule at `0` matches is not firing
   because nothing satisfies its conditions.

If the rule is enabled and the pipeline is running, the problem is usually in
the rule itself rather than in the engine. The most common causes are a regex
that matches everything, a `Contains` condition holding regex anchors, or an
OR branch that dropped its guard. Those are catalogued with worked examples in
[Debugging Rules](../channel-pipeline/debugging-rules.md).

Two run outcomes are easy to misread:

- A run whose status badge reads `Capped` stopped early because it would have
  created more channels than the per-run safety cap allows. The channels it
  already created stay in place, and re-running continues from where it stopped.
  The cap lives at **Settings → Channel Pipeline**, under **Runaway Safety Cap**.
  See [Runaway Safety Cap](../channel-pipeline/runaway-safety-cap.md).
- A run reporting channels updated but `0` created, when you pointed it at a
  fresh group, is usually a merge-scope problem rather than a matching problem.
  See
  [`MERGE_SCOPE_NOT_TARGET_GROUP`](../channel-pipeline/debugging-rules.md#merge_scope_not_target_group).

## Channel names weren't normalized

**Symptom:** a Channel Pipeline run completed, but the channel names are the raw
provider names, and merging into existing channels matched far fewer streams
than you expected.

Open the run in **Execution History** and look for this warning:

> Normalization applied no changes — disabled groups referenced

The rules listed underneath reference normalization groups that are disabled or
no longer exist, so stream names were never normalized before the rule
conditions ran. Enable the listed groups under **Settings → Channel
Normalization**, then re-run.

If normalization is enabled and the names still don't match what you typed,
suspect a Unicode mismatch before you suspect the rule. ECM canonicalises stream
names, strips certain invisible characters, and folds superscript letters and
digits to ASCII **before** any condition is evaluated, so a pattern typed
against the raw bytes will not match. The
[Unicode suffix surprises](../channel-pipeline/debugging-rules.md#unicode-suffix-surprises)
section explains how to confirm this with the Test Rules trace.

## EPG problems

EPG has its own symptom table covering missing guide data, wrong programmes,
stuck downloads, Schedules Direct limits, and dummy EPG template output. Go
straight to [Troubleshoot EPG issues](../epg/troubleshoot-epg.md).

## Restore problems

Restore failures also have a dedicated article, with the exact refusal messages
and what each one means: see
[Troubleshoot a Restore](../backup-restore/troubleshoot-restore.md).

One restore outcome deserves attention here because of what it asks of you.
If a restore ends with:

> Restore failed — state could NOT be fully rolled back

then a failure occurred and ECM's automatic rollback could not remove everything
it had created. The instance is in an indeterminate state, and the banner lists
the residue under **Manual cleanup required**. Work through that list before
using the instance again.

## Alerts aren't arriving

If an alert channel is configured but nothing reaches you, the cause is nearly
always a toggle rather than a delivery failure. Work the checklist in
[Notifications & Alert Methods](../notifications/index.md), which orders the
causes by how often they are the answer.

If every toggle is correct, the destination provider is probably rejecting the
message. That surfaces in the backend logs under `[ALERTS-SMTP]`,
`[ALERTS-DISCORD]`, or `[ALERTS-TELEGRAM]` at warning or error level. See
[Read the logs](read-the-logs.md) for how to filter to those tags.

## Going deeper

- [Read the logs](read-the-logs.md): the log format, the severity levels, and the tag vocabulary used above.
- [UI banners and warnings](ui-banners-and-warnings.md): the full catalogue of persistent banners, including the ones referenced here.
- [Recovery patterns](recovery-patterns.md): once you know what went wrong, how to undo it.
- [Gather support information](gather-support-information.md): what to collect before asking for help.
- [`docs/runbooks/`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/runbooks/README.md): incident-grade procedures for when a troubleshooting session has become an outage.
