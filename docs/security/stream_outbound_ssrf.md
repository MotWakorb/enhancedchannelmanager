# Stream outbound SSRF boundary

ECM applies the shared `ssrf_outbound_mode` policy to stream previews, bitrate
measurement, ffprobe metadata collection, and FFmpeg black-screen/transcode
operations.

HTTPX-backed preview and bitrate requests use resolve-once connection pinning.
Every A/AAAA answer is checked, the socket connects to the validated address,
the original hostname remains the HTTP `Host` and TLS SNI name, and every
redirect is independently validated. Redirect chains are capped at five.
Cloud metadata, link-local, multicast, reserved, and malformed destinations
remain denied in both modes. RFC1918, shared-address-space, loopback and IPv6
unique-local (`fc00::/7`) targets remain available only in `lan_friendly` mode
so configured local IPTV and Dispatcharr installations continue to work.

IPv6 unique-local addresses joined the LAN band in bead
`enhancedchannelmanager-m1s9w` (Policy: ULA is the home network). Until then `fc00::/7` was
always denied, and a Docker network with IPv6 on an `fd00::/8` subnet, which
answers a service name with an RFC1918 A record and a ULA AAAA record, had its
whole answer refused, cutting ECM off from Dispatcharr and the media servers
on it. `is_lan_band` counts ULA as LAN, so the public-to-LAN refusals below
and the `public_only` lockout check cover it. Tests:
`backend/tests/security/test_m1s9w_ula_home_network.py`.

## Cloud metadata and host-service addresses

Most cloud metadata services answer on a link-local address, which is always
denied, or on an IPv6 unique-local one, which is denied as an exact /128
(ULA itself is the LAN band since bead m1s9w). Three answer outside them, and
each is on the always-on deny list as an exact /32, in both modes (bead
`enhancedchannelmanager-v4ed6`, `security/ssrf.py` `_ALWAYS_ON_V4`):

| Address | Service | Before v4ed6 |
|-|-|-|
| `100.100.100.200` | Alibaba Cloud ECS metadata (RAM-role STS credentials) | Allowed under `lan_friendly`: it is in RFC 6598 `100.64.0.0/10`, the LAN band |
| `168.63.129.16` | Azure WireServer (guest agent, VM extension settings, health probes) | Allowed in both modes: it is a public address |
| `192.0.0.192` | Oracle Cloud Classic metadata | Denied already, by the not-global backstop (`192.0.0.0/24`); listed so the denial does not depend on the stdlib's `is_global` table |

The other well-known addresses were already denied, and stay so:

| Address | Service | Denied by |
|-|-|-|
| `169.254.169.254` | IMDS on AWS, GCP (`metadata.google.internal`), Azure, Oracle OCI, DigitalOcean, Hetzner, OpenStack, Linode, Vultr, IBM Cloud | `169.254.0.0/16` |
| `169.254.170.2`, `169.254.170.23` | AWS ECS task metadata, EKS Pod Identity | `169.254.0.0/16` |
| `169.254.0.23` | Tencent Cloud metadata | `169.254.0.0/16` |
| `169.254.42.42` | Scaleway metadata | `169.254.0.0/16` |
| `fd00:ec2::254`, `fd00:ec2::253`, `fd00:ec2::123`, `fd00:ec2::23` | AWS IMDS, Route 53 Resolver, Time Sync and EKS Pod Identity over IPv6 | `fd00:ec2::/32` (exact /128s for IMDS and Pod Identity from bead m1s9w; the whole /32 since bead ws3fa) |
| `64:ff9b::/96`, `64:ff9b:1::/48` | NAT64 (RFC 6052, RFC 8215): an IPv4 address reached through a NAT64 gateway, such as `64:ff9b::a9fe:a9fe` | The prefixes themselves (bead ptzqs), whatever IPv4 address they carry |
| `2001::/32` | Teredo (RFC 4380) | The prefix itself (bead ptzqs) |
| `::/96` except `::1` | IPv4-compatible IPv6 (RFC 4291, deprecated), such as `::a9fe:a9fe` | The block itself (bead wntmc), whatever IPv4 address it carries |
| `fd20:ce::254` | GCP metadata over IPv6 | Exact /128 (`fc00::/7` until m1s9w) |
| `fd00:42::42` | Scaleway metadata over IPv6 | Exact /128 (`fc00::/7` until m1s9w) |
| `fd00:c1::a9fe:a9fe` | Oracle Cloud (OCI) IMDS over IPv6, as cloud-init's Oracle datasource uses it | Exact /128 (`fc00::/7` until m1s9w) |
| `fe80::a9fe:a9fe` | OpenStack metadata over IPv6 | `fe80::/10` |

An IPv4-mapped (`::ffff:100.100.100.200`) or 6to4 (`2002:6464:64c8::`) form
is unwrapped and checked as the IPv4 address it carries. The IPv4-compatible
form (`::100.100.100.200`) is not unwrapped; it is denied whole.

The rest of `100.64.0.0/10` still follows the toggle. Tailscale gives peers
addresses there and runs its MagicDNS resolver on `100.100.100.100`, so a
Tailscale peer stays reachable under `lan_friendly`. A Tailscale peer whose
address is exactly `100.100.100.200` would be refused; Alibaba's resolvers
(`100.100.2.136`, `100.100.2.138`) are DNS servers with no credential
service and are not listed. Tests:
`backend/tests/security/test_v4ed6_cloud_metadata_always_denied.py` and the
corpus in `backend/tests/test_ssrf_guard.py`.

## Media-server clients

The Emby, Plex, and Jellyfin clients (`emby_client.py`, `plex_client.py`,
`jellyfin_client.py`) send every request through the same pinned transport,
`SSRFPinnedTransport`, under the live `ssrf_outbound_mode` (bead
`enhancedchannelmanager-cl8z5`). Their base URL is also checked on Save and on
restore by `_sanitize_base_url`, which lets a name that does not resolve
through; that check alone left a DNS-rebinding window, because the name was
resolved again at connect time. Now each request resolves the name once,
checks every answer, and connects to the checked address with the hostname kept
for `Host`, SNI and certificate verification. A lookup failure fails closed
after the transient retries described below. A refusal raises the client's own
error with fixed text naming the server, and the reason goes to the server log
through the media redactor. The clients do not follow redirects. Because the
transport is explicit, httpx's environment proxy settings do not apply to these
clients. Tests: `backend/tests/security/test_cl8z5_media_client_outbound_pin.py`.

## Dispatcharr clients

Every connection ECM makes to the Dispatcharr URL is pinned the same way (bead
`enhancedchannelmanager-8mpbh`). Before this, the Dispatcharr URL was checked
only on Save and on restore, and a name that answered with a public address
then (or did not resolve at all) and `169.254.169.254` later, or a loopback or
LAN address under `public_only`, received the Dispatcharr password, API key or
JWT. Four paths carry those credentials, and each one now resolves the name
once per connection under the live `ssrf_outbound_mode`, checks every answer,
and connects to the checked address with the hostname kept for `Host`, SNI and
certificate verification:

| Path | Module | How it is pinned |
|-|-|-|
| REST client (every API call, login and token refresh) | `dispatcharr_client.py` | `SSRFPinnedTransport` on the client's `httpx.AsyncClient`, also after a pool self-heal rebuild |
| Test Connection (`POST /api/settings/test`) | `routers/settings.py` | `SSRFPinnedTransport` on the probe client |
| Dispatcharr login provider | `auth/providers/dispatcharr.py` | `SSRFPinnedTransport` |
| `channel_stats` WebSocket (JWT in the URL) | `channel_stats_subscriber.py` | `validate_outbound_target`, then `connect(host=<checked IP>, port=..., proxy=None)`; the URL keeps the name for `Host`, SNI and the certificate check |

A Dispatcharr host on the LAN or a Docker network (for example a compose
service `dispatcharr` resolving to `172.18.x.x`) keeps working under
`lan_friendly`. Under `public_only` such a host is already refused on Save.

A refusal raises `media_connection_errors.OutboundRefusedError` with fixed text
naming Dispatcharr and no URL, address or credential:

```
Dispatcharr server address is refused by the outbound address policy, so no connection was made.
Dispatcharr server address could not be resolved, so no connection was made. Check the address and DNS.
```

The reason goes to the server log (`[DISPATCHARR] Request refused before
connecting:`, `[SETTINGS-TEST]`, `[AUTH-DISPATCHARR]` or `[WS]`), scrubbed of
registered credentials. `OutboundRefusedError` is an `SSRFError`, so the DBAS
sync and the stream prober classify it as ECM's own policy, and not an httpx
error, so none of the retry rules for transient network faults repeat it: the
client's 429 backoff, 401 refresh and debug-bundle retries all stop at the
first refusal. A transient lookup failure gets the transport's own two short
retries first. A router that maps Dispatcharr errors through
`upstream_http_exception` answers 502 with the fixed text; the
unauthenticated readiness endpoint reports the fixed label `refused before
connecting`.

Because the mode now governs these connections, Dispatcharr login included,
`PATCH /api/settings/security` refuses to switch to `public_only` when the
saved Dispatcharr URL or an enabled Emby, Plex or Jellyfin base URL is
allowed under the current mode and refused under `public_only`. Otherwise an
admin could cut ECM off from Dispatcharr and, with local login disabled, lock
everyone out. The 400 names the servers, not their addresses, and nothing is
saved. A saved name that does not resolve does not block the change (it
cannot be judged); loosening or keeping the mode is not checked.

Keep-alive pooling still works: the transport keeps one socket-layer pool per
origin, keyed by the checked address, so consecutive requests that resolve to
the same address reuse a connection. The pool limits (20 connections, all 20
kept alive between requests, 5 s expiry; before bead r7glh only 5 were kept, so
a burst of concurrent requests reopened the rest each time) are passed to that
socket-layer transport, because
httpx ignores `AsyncClient(limits=...)` once a transport is given. The
cross-instance sync client for a sync target (`tasks/dbas_sync_client.py`) is
built the same way, with the target's TLS verification setting carried to the
socket layer (bead xgp4y); before that it had its own transport, which
resolved the name on the event loop with no retry for a transient lookup
failure and without these pool limits. The cost is
one lookup per request, run in a worker thread and bounded by the request's
connect timeout (see "DNS and preview startup"). Because the transport is
explicit, the `HTTP_PROXY` and `HTTPS_PROXY` environment variables no longer
apply to Dispatcharr requests; the WebSocket passes `proxy=None` for the same
reason. Tests: `backend/tests/security/test_8mpbh_dispatcharr_client_outbound_pin.py`.

## Cloud backup adapters

`backend/tests/test_ssrf_chokepoint_guard.py` holds every module in
`backend/cloud_storage/` to the chokepoint, with no exemptions. WebDAV
connects to the address `preresolve_endpoint` checked. OneDrive sends every request through
`SSRFPinnedTransport` to its two fixed Microsoft hosts (bead
`enhancedchannelmanager-73dgw`), and for a backup over 250 MB to one
upload-session host (see "The OneDrive upload-session exception" below),
including each `@odata.nextLink` page of a
listing (bead `enhancedchannelmanager-3nwcs`), and follows no redirect. That
is what made it a supported provider, reachable from Test Connection and the
backup task (bead `enhancedchannelmanager-td9iy`); tests:
`backend/tests/test_td9iy_onedrive_supported.py`. Google Drive sends every
request through `SSRFPinnedTransport` to its two fixed Google hosts (bead
`enhancedchannelmanager-9buo8`), and Dropbox to its three fixed Dropbox hosts
(bead `enhancedchannelmanager-nponj`; see "Dropbox" below). The guard checks
what all three do with httpx, not only that the import is tagged: every client
must be built on `SSRFPinnedTransport`. S3 checks the endpoint host before the
SDK call, and the SDK then resolves it again.

### The file being uploaded

The DBAS backup task opens the ZIP and its `.sha256` once, before the first
target, and every adapter reads those open files; none re-opens a backup by
path (bead `enhancedchannelmanager-dn77m`). The open
(`cloud_storage/types.py`, `open_upload_file`) uses `O_NOFOLLOW` and
`O_NONBLOCK`, and an `fstat` of the open descriptor must show a regular file.
A backup name swapped for a symlink, which needs write access to the backups
folder, is uploaded to no target: each fails with `The backup file is a
symbolic link or not a regular file, so it was not uploaded`. A swap after the
open changes nothing that is sent.

Reads are positional and bounded: S3 hands boto3's `upload_fileobj` a view of
the open file; WebDAV and OneDrive's one-request upload (up to 250 MB) stream
an async body in 1 MiB pieces with a `Content-Length`; OneDrive sessions,
Google Drive and Dropbox read one chunk per request. No adapter reads a backup
whole. OneDrive keeps its 250 MB switch to an upload session rather than
lowering it: a lower switch would send nearly every backup to the
upload-session host exception below, for no memory gain now that the
one-request body streams.

### The Google Drive adapter

`gdrive_adapter.py` uses no Google SDK. The image never shipped
`google-api-python-client` or `google-auth`, so the SDK-based adapter failed
at import for every operation. The adapter now signs the service account's
JWT with `cryptography`, which the image already ships, and calls Google with
httpx. It reaches exactly two hosts, over `https` on port 443:

| Host | What for |
|-|-|
| `oauth2.googleapis.com` | `POST /token`: the JWT-bearer grant (RFC 7523) that trades the signed assertion for an access token. |
| `www.googleapis.com` | Drive v3 (`/drive/v3/files`): find, create and delete folders and files, and list a folder. Resumable uploads (`/upload/drive/v3/files`) and the upload-session URL Google returns. |

No other host is needed. The upload-session URL comes from Google, so it goes
through the same host check as every other URL before it is used. The
`webViewLink` stored with an upload is for display and is never fetched.

The controls:

- `_checked_url` refuses any URL that is not `https` on one of the two hosts
  on the default port with no userinfo, before any lookup.
- Every request goes through `SSRFPinnedTransport`: one lookup, every answer
  checked under the live outbound mode, then a connection to the checked
  address with the hostname kept for TLS and `Host:`.
- Redirects are not followed; a 3xx is a failed request.
- The service-account key's `token_uri` is never read. The SDK sent the token
  exchange there, which is why bead `uomwu` had to pre-check it. The token
  endpoint is now a constant.
- The Folder ID, and every file or folder ID Drive returns, must match
  `[A-Za-z0-9_-]{1,256}` before it reaches a URL path.

**Scope.** The token asks for the full Drive scope,
`https://www.googleapis.com/auth/drive`. The narrower `drive.file` scope
covers only files the app created or opened, so it cannot see a folder or
shared drive that the operator creates and shares with the service account,
which is how a target is set up. A service account reaches only what is shared
with it, so its reach is exactly what the operator shares. Share only the
backup folder or the backup shared drive with it, nothing else.

Failures show fixed category text. The log gets the folder ID, the file name,
the byte count and the exception type. It never gets Google's error text, the
access token, the signed assertion, the private key or the upload-session URL.

Tests: `backend/tests/security/test_9buo8_gdrive_httpx_pinned.py`, against an
in-memory fake of both hosts at the socket layer
(`backend/tests/_fake_google_drive.py`). They prove the request paths against
Google's documented request shapes, not behaviour against the real service.

### The OneDrive upload-session exception

A backup larger than 250 MB, the most Graph's one-request upload takes,
goes through a Graph upload session (bead `enhancedchannelmanager-0mr9t`).
`createUploadSession` on `graph.microsoft.com` answers with an `uploadUrl`,
and the file is sent to it in ordered byte ranges. That URL's host is the
one host OneDrive reaches outside its two fixed hosts. The exception is held
narrowly, in `backend/cloud_storage/onedrive_adapter.py`:

- **Where the URL comes from.** Only the `uploadUrl` field of a
  `createUploadSession` response, which was itself a request to
  `graph.microsoft.com` through `_checked_url`. Nothing else is accepted as
  an upload destination.
- **What it must be.** `https`, on the default port 443, with no user info,
  on a host matching
  `\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sharepoint\.com\Z` (the lowercased
  host): exactly one DNS label under `sharepoint.com`, such as
  `contoso.sharepoint.com` or `contoso-my.sharepoint.com`. Anything else is
  refused before a request is made, and is not contacted to cancel either.
- **Source of the pattern.** Microsoft 365 URLs and IP address ranges,
  endpoint set 31, "SharePoint Online and OneDrive for Business":
  `*.sharepoint.com`, TCP 443. The Graph upload-session pages do not name the
  host of a business `uploadUrl`; their only example is a personal OneDrive
  host (`*.up.1drv.com`). The pattern rests on Microsoft's published endpoint
  list, not on a statement in the Graph documentation. It is narrower than
  that list's wildcard: tenant hosts are one label. Personal OneDrive hosts
  are left out because ECM signs in as an app, and app-only sign-in cannot
  reach a personal drive. Only the global cloud's hosts are listed, as ECM
  reaches only the global `graph.microsoft.com`.
- **Pinned like everything else.** Each request to the URL goes through
  `SSRFPinnedTransport`: one lookup, every answer checked under the live
  outbound mode, a connection to the checked address. So a `sharepoint.com`
  name that resolves to a metadata or private address is still refused.
  Redirects are not followed; a 3xx fails the range.
- **No bearer.** Graph documents the URL as pre-authenticated and says not to
  send `Authorization` to it, so ECM's Graph token never goes there.
- **A secret.** The URL's path and query authenticate the upload. Refusals
  and failures carry fixed text that names neither the URL nor its host, and
  the adapter never logs it. Two infrastructure lines written for every
  outbound request may name its host, and only by origin: the chokepoint's
  DEBUG `[SSRF] Validated outbound` record, and httpx's request line, which
  `log_utils.install_http_client_log_redaction` cuts to the origin (bead
  `enhancedchannelmanager-evoj1`).
- **Bounded.** Ranges are 10 MiB, a multiple of the 320 KiB Graph requires
  and under its 60 MiB per-request cap, read from the open file one at a
  time. A range that fails with a 5xx or a dropped connection is retried
  three times, after 1, 2 and 4 seconds; any other failure is not retried.
- **Cancelled on failure.** Once ranges are being sent, any failure sends
  `DELETE` to the URL (no bearer, pinned) and the upload fails.

Tests: `backend/tests/test_0mr9t_onedrive_upload_session.py`, and the
allowlist tests in `backend/tests/test_ssrf_chokepoint_guard.py`, which pin
the pattern and refuse hosts outside it.

### Dropbox

`dropbox_adapter.py` calls Dropbox's HTTP API with `httpx` on
`SSRFPinnedTransport` (bead `enhancedchannelmanager-nponj`). It replaced the
Dropbox SDK, which opened its own `requests` connections and kept the adapter
exempt from the guard (bead `enhancedchannelmanager-jg3qf`). Neither `dropbox`
nor `requests` is a dependency; the guard's
`test_the_dropbox_sdk_is_not_a_dependency` fails if either is added.

- **Hosts.** The adapter reaches only `api.dropboxapi.com` (the token and RPC
  endpoints), `content.dropboxapi.com` (uploads) and `api.dropbox.com` (an
  alternative token host Dropbox documents). `_checked_url` refuses any URL
  that is not `https` on one of them on the default port, or that carries
  user info, before any lookup. The operator supplies only tokens and app
  credentials, never a URL.
- **Every request is pinned.** One lookup, every record checked under the
  live outbound mode, then a connection to the checked address with the host
  name kept for TLS SNI and `Host:`. A poisoned resolver cannot send the
  refresh token, the app secret or the bearer token to a metadata or LAN
  address. TLS is always verified; a target's `insecure` flag does not apply.
- **No redirects.** A 3xx is a failed request.
- **Errors.** A failed upload or Test Connection shows fixed category text,
  never Dropbox's error text. A refusal by the outbound policy shows
  `refusal_operator_text` for "The Dropbox endpoint", with the reason in the
  log. No token, key or secret is logged.

Because the transport is explicit, `HTTP_PROXY` and `HTTPS_PROXY` do not apply
to Dropbox requests. Tests:
`backend/tests/security/test_nponj_dropbox_outbound_pin.py`.

## M3U and EPG source fetches

Dispatcharr refreshes M3U accounts and EPG sources itself. ECM reads a
provider URL on its own in three places, and each read goes through
`security.stream_outbound.stream_request` under the live `ssrf_outbound_mode`
(bead `enhancedchannelmanager-nhwb1`):

| Read | Module | URL comes from |
|-|-|-|
| Stream metadata (`GET /api/m3u/accounts/{id}/stream-metadata`) | `routers/m3u.py` | The M3U account in Dispatcharr. For an Xtream Codes account ECM builds `<server_url>/get.php?username=...&password=...`, so the URL carries the account's credentials; otherwise it is `server_url` itself. |
| LCN lookup (`GET /api/epg/lcn`, `POST /api/epg/lcn/batch`) | `routers/epg.py` | The `url` of each XMLTV EPG source in Dispatcharr. |
| Guide migration preview and apply | `routers/epg.py` (`_load_xmltv_migration_index`) | The `url` of the XMLTV sources involved. |

An admin sets these URLs (in ECM or Dispatcharr). The provider controls what
its name resolves to and where it redirects. Before this bead the stream
metadata read used a plain `httpx.AsyncClient` with `follow_redirects=True`,
and the LCN lookups used plain clients too, so a name that rebinds, or a
redirect, could send the request (Xtream Codes credentials included) to
`169.254.169.254`, or to loopback or the LAN under `public_only`. The guide
migration read already used the DBAS `_PinnedSSRFTransport`, which checks each
request on the event loop with no lookup bound; it now uses the same path as
the other two.

Each request and each redirect hop is checked and pinned by
`SSRFPinnedTransport`: one lookup bounded by the connect timeout (10 s), every
answer checked, and the connection made to the checked address with the name
kept for `Host`, SNI and the certificate check. `stream_request` follows
redirects itself, one hop at a time, so every hop gets its own lookup and
check, and it stops after five (`MAX_REDIRECTS`). On these reads a redirect is
also refused when:

- it goes from `https` to `http`, as on every outbound path except stream
  media (see below);
- it goes from a hop that connected to a public address to one in the LAN
  band (RFC1918, `100.64.0.0/10`, loopback), whatever the mode. This holds
  for every `stream_request` caller (see "Public-to-LAN redirects on stream
  previews and probes" below); a LAN source redirecting within the LAN, or
  out to the internet, is unaffected;
- its `Location` is not an http or https URL (`file:`, `data:`, `gopher:`) or
  cannot be parsed. This holds for every `stream_request` caller.

A hop to another origin keeps only `Range`, `Accept`, `Accept-Encoding`,
`User-Agent` and `If-*`; every other request header (`Authorization`,
`Cookie`, a caller's own) stays with its origin. This also holds for every
`stream_request` caller.

Stream previews and probes refuse the same redirect (next section).

Bodies are read raw and bounded (`services/bounded_body.py`, bead
`enhancedchannelmanager-eyjxn`). ECM asks for `Accept-Encoding: gzip` and
inflates at most two gzip layers (`Content-Encoding`, then a `.gz` file),
each held to the cap, so a gzip bomb stops at the cap:

| Read | Raw download cap | Inflated cap | Reads |
|-|-|-|-|
| XMLTV channel header (LCN lookups, guide migration) | 25 MB (`_XMLTV_HEADER_MAX_DOWNLOAD`) | 30 MB (`_XMLTV_HEADER_MAX_DECOMPRESSED`) | One GET, streamed, stopped at the first `<programme>`. No HEAD or `Range`, so `Content-Length` and a server that ignores `Range` change nothing. |
| M3U playlist (stream metadata) | 200 MB (`M3U_FETCH_MAX_BYTES`) | 200 MB | The whole playlist, which is parsed line by line for `tvg-id`. |

Past a cap the read stops and the source is named: `The channel header of EPG
source 'Guide' inflates to more than 30 MB, so ECM stopped reading it.` or
`M3U account 'Provider' sent more than 200 MB, so ECM stopped reading it.`
The Xtream Codes playlist URL is built with `urlencode` (bead
`enhancedchannelmanager-40t4k`), so a username or password with `&`, `#` or a
line break reaches the provider as one value and is scrubbed from logs whole.

Because the transport is explicit, `HTTP_PROXY` and `HTTPS_PROXY` do not apply
to these reads.

A refusal never quotes the URL, the address or a credential. The operator text
names the account or source (`security.ssrf.outbound_source_refusal_message`):

```
The address of M3U account 'Provider', or an address it redirected to, is refused by the outbound address policy, so no connection was made.
The address of EPG source 'Guide', or of an address it redirected to, could not be resolved, so no connection was made. Check the address and DNS.
M3U account 'Provider' redirected more than 5 times, so ECM stopped following it.
M3U account 'Provider' redirected from https to http, which the outbound address policy refuses, so no connection was made.
M3U account 'Provider' redirected to a local network address from a public one, which ECM refuses, so no connection was made.
M3U account 'Provider' redirected to an address that is not an http or https URL, so ECM did not follow it.
```

Stream metadata answers 502 with `Failed to fetch M3U file: ` and that text.
The LCN lookup skips a refused or oversized source and goes on to the next;
when nothing is found its 404 detail names the skipped sources, and the batch
answer lists them under `warnings`. The migration read answers 400. The log line
(`[M3U] ... refused before connecting:`, `[EPG-LCN]`, `[EPG-MIGRATION]`)
carries the chokepoint's reason, scrubbed, and the source ID.

Switching to `public_only` is not refused for an M3U account or EPG source on
the LAN (an xteve or tvheadend guide, say), unlike Dispatcharr and the media
servers. Those reads are on-demand helpers, not ECM's connection to the
services it depends on, and a refused read names the source when it happens.
Checking every account and source first would also put a Dispatcharr call and
one lookup per source into the settings save. The **Where backups can be
sent** card says so. Tests:
`backend/tests/security/test_nhwb1_m3u_epg_fetch_outbound_pin.py`; the
chokepoint guard (`backend/tests/test_ssrf_chokepoint_guard.py`) scans both
routers.

## Public-to-LAN redirects on stream previews and probes

Bead nhwb1 refused a redirect from a public address into the LAN band only on
the M3U and XMLTV reads. Every other `stream_request` caller followed it under
`lan_friendly`, and a direct stream preview relays the body to the browser.
A public provider could therefore make ECM fetch a page on the operator's
network and show it in the browser of the ECM user who opened the preview
(the body goes to that user, not back to the provider). `stream_request` now
refuses that redirect by default
(`refuse_public_to_lan_redirect=True`, bead `enhancedchannelmanager-7zp2t`), so
every caller gets it, and the loopback relay inherits it for its first fetch
and for every HLS resource it fetches for FFmpeg:

| Path | Module | Relays a body? | Refused |
|-|-|-|-|
| Direct stream preview, passthrough | `routers/stream_preview.py` (`stream_request`) | Yes, raw to the browser | Yes |
| Direct stream preview, transcode and video-only | `routers/stream_preview.py` (relay, then FFmpeg) | Yes, as FFmpeg's output | Yes, first fetch and every HLS resource |
| Dispatcharr channel preview, all modes | `routers/stream_preview.py` | Yes | Yes. A Dispatcharr on the LAN redirecting within the LAN is unaffected |
| ffprobe metadata probe, resdet frame, black-screen detection | `stream_prober.py` (relay) | No: a measurement | Yes |
| Bitrate sample, its HLS variant playlist and segments | `stream_prober.py` (`_bitrate_request`) | No: a measurement | Yes |
| Playback sample | `tasks/playback_probe.py` (relay) | No: a measurement | Yes |

The probes do not relay a body, but a followed redirect is still a request
into the LAN, and what the probe measured (codec, resolution, bitrate, a
playable stream or not) is reported. No documented flow needs it: a LAN
source (xTeVe, tvheadend, an HDHomeRun) is reached directly or redirects
within the LAN, and a provider's CDN is public. A provider that redirects to
a CDN node on the operator's LAN would be refused; point the stream at that
node instead. No ECM caller passes `refuse_public_to_lan_redirect=False`.

A refused preview answers 403 with fixed text:

```
The stream redirected to a local network address from a public one, which ECM refuses, so no connection was made.
```

A refused probe is saved as an ECM-side error (no strike, like every other
outbound-policy refusal), and the run report names it: `Refusing redirect from
a public address to a local network address`. Tests:
`backend/tests/security/test_7zp2t_stream_public_to_lan_redirect.py`.

### Resources a public playlist lists

A playlist can name a LAN address without any redirect. Each resource an HLS
playlist lists (a segment, a child or variant playlist, a key) inherits the
playlist's standing (bead `enhancedchannelmanager-5bjhu`): when the playlist
was served from an address outside the LAN band, the resource's first hop is
refused before connecting if it is in the LAN band, with the same
`PublicToLanRedirectError` and the fixed text `Refusing a local network
address listed by a playlist served from a public address`. A resource's
standing comes from the playlist that listed it, so a public master playlist
pointing at a public variant that lists LAN segments is refused at the
segments, and a public master listing a LAN variant is refused at the
variant. A playlist served from the LAN listing LAN resources, or any
playlist listing public resources, is unaffected. A URL listed by both a LAN
and a public playlist is treated as listed by the public one. This holds in
the relay (previews in transcode and video-only mode, and the relay-based
probes) and in the bitrate sample's own HLS walk (`served_from_public_address`
in `security/stream_outbound.py`). Passthrough preview does not parse
playlists: it relays the playlist's bytes, and ECM fetches nothing the
playlist lists on that path.

### A LAN stream of a public M3U account

A provider writes its own M3U, so a stream URL can itself be a LAN address,
or a name that resolves into the LAN, with no redirect involved. Under
`lan_friendly` ECM connected to it as to any LAN source, and a passthrough
preview relayed the body raw to the browser. Bead
`enhancedchannelmanager-cwa39` (Trade-off: split-DNS caches of a public
provider break) applies the public-to-LAN rule
to that first hop: a stream preview and every probe refuse a stream whose
address is in the LAN band when its M3U account's server is public.

- **Which account is public.** ECM looks up the account's `server_url` the
  way a pinned request would, under the live mode, and the account is public
  when any checked record is outside the LAN band. Judging by the first
  record alone (as a pinned connection picks its address) would let a
  provider add one LAN record, sorted first, and have its account taken for a
  LAN one while Dispatcharr still reaches the public record. The lookup runs
  only when a stream hop is in the LAN band, once per preview or probe
  (concurrent hops share it), and it does not count against the hop's connect
  timeout, so public streams cost nothing extra.
- **Accounts ECM cannot classify.** An account with no `server_url` (an
  uploaded M3U file) is not public: the operator supplied the list. A stream
  with no M3U account (a custom stream) is not checked. An account whose
  `server_url` does not resolve, is refused by the policy, or cannot be read
  from Dispatcharr counts as public: only its LAN streams are refused, and a
  provider controls its own DNS, so a name that stops resolving must not open
  the LAN.
- **Where.** `security/stream_outbound.py`: the preview
  (`routers/stream_preview.py`, every mode) and the prober
  (`StreamProber.probe_stream`, which covers ffprobe, resdet, the bitrate
  sample, black-screen detection and the playback probe) run their fetches
  inside `stream_media_source(M3UAccountSource)`. Every `stream_request` hop in
  that scope, and every direct UDP/RTP/RTMP input, is checked in the pinned
  transport before any socket. The Dispatcharr channel preview has no M3U
  account and is not affected; nor are ECM's other connections made while a
  probe runs (the Dispatcharr stats push uses its own client).
- **What the operator sees.** The refusal is `PublicAccountLanStreamError`, a
  `PublicToLanRedirectError`, listed in `OPERATOR_SAFE_EXCEPTION_TYPES`. A
  preview answers 403 with `The stream is on a local network address, but its
  M3U account's server is on the internet, which ECM refuses, so no connection
  was made. A local cache of an internet provider (split DNS) is refused by
  design.` A probe is saved with status `error` (no strike, nothing sent to
  Dispatcharr) and the reason `Refusing a local network address for a stream
  whose M3U account's server is public; local caches of an internet provider
  (split DNS) are refused by design`, which the run's failure breakdown groups.
  When ECM could not check the server and counted it as public, the texts say
  that instead (`server_checked=False`): the preview's `... ECM could not
  check where its M3U account's server is, so it counts as on the internet
  ...` and the probe's `Refusing a local network address for a stream whose
  M3U account's server ECM could not check; it counts as public until ECM can
  look it up`. A Docker service name that only Dispatcharr's network resolves
  is the common cause.

By design, a split-DNS cache that answers a public provider's edge name with
a LAN address is refused, whether the stream URL, a redirect or a playlist
entry names it. A provider whose own server name the operator's DNS also
answers locally is a LAN account, and its LAN streams work.

### What the rule does not stop

The account's standing comes from a lookup of its `server_url`, and the
provider controls that name's DNS. A provider that answers ECM's lookup of its
server name with LAN addresses only (and none public, for example by timing
the answer to miss Dispatcharr's refresh) makes its account a LAN account,
and its LAN streams are then allowed. Under `public_only` every LAN address is refused
regardless, so that is still the setting that closes the class. Direct
UDP/RTP/RTMP inputs are judged on ECM's lookup, while FFmpeg resolves the name
again (the race documented under `validate_stream_subprocess_url`). Tests:
`backend/tests/security/test_cwa39_public_account_lan_stream.py`.

## Redirect scheme downgrades

Redirect re-validation refuses an `https` → `http` downgrade by default.
Provider-media probes and direct stream previews explicitly permit it. Providers commonly answer
`https://<portal>/live/<user>/<pass>/<id>.ts` with a 302 onto a plain-HTTP edge
node. That hop is unencrypted. This compatibility policy does not guarantee
that a provider's redirect URL contains no credentials.

The waivers are scoped to probing (ffprobe metadata, resdet, bitrate measurement,
black-screen detection) and direct stream previews, and cover only the scheme downgrade. The denylist,
resolve-once connection pinning, per-hop re-validation, redirect chain cap, and
cross-origin credential stripping still apply. Authenticated Dispatcharr channel
previews, EPG fetches, cloud backup targets, and sync targets keep refusal. Each
downgrade that is followed is logged.

These boundaries are exercised by `test_probe_scheme_downgrade.py` and
`test_preview_provider_policy.py` under `backend/tests/security/`, including
later HLS resources and the channel proxy's bearer header.

## DNS and preview startup

The stream adapter runs DNS validation in worker threads, with at most two retries
on transient `EAI_AGAIN` only (100 ms then 200 ms). Permanent errors, empty answers,
and denied addresses fail closed. The shared synchronous validator still performs
one lookup per invocation. A successful lookup validates every answer and pins the
connection without a second provider DNS lookup. `test_stream_dns_retry.py` covers
the retry bounds, off-event-loop resolution, and mixed-answer refusal.

The whole check, every attempt and the backoff between them, is bounded (bead
`enhancedchannelmanager-2of26`). `SSRFPinnedTransport` gives it the request's
connect timeout and passes what is left of it to the socket connect, so the
lookup and the connect share one connect timeout, as they did when httpcore
looked the name up itself; a request without a connect timeout, and
`validate_outbound_target` (the Dispatcharr live-stats WebSocket), get
`DEFAULT_LOOKUP_TIMEOUT` (10 s, the WebSocket's own open timeout). At the
deadline the check fails closed as a name that could not be resolved (a
transient `DNSResolutionError`), so a slow or dead resolver costs a request
its connect timeout, not several resolver timeouts. getaddrinfo cannot be
interrupted: a lookup abandoned at its deadline keeps its thread until the
resolver gives up, and its answer is discarded. The lookups therefore run on
their own pool of `LOOKUP_WORKERS` (16) threads, not the event loop's default
executor, so a dead resolver holds at most 16 threads and cannot starve other
`to_thread` work; a lookup still queued when its caller gives up is cancelled
before it starts. `backend/tests/security/test_2of26_bounded_lookup.py` covers
the bound, the retries within it, the remaining connect timeout and the thread
cap.

Previews open the same upstream response they will consume before sending browser
headers. Policy refusal is HTTP 403, DNS/connect/UA configuration failure is 502,
upstream HTTP rejection is 502 with its status code, and upstream timeout is 504.
Messages omit provider URLs, headers and raw client exceptions. Preview startup
uses a 10-second connect timeout and 30-second I/O timeout (not a viewing limit).
Disconnect cleanup closes responses/relays and terminates/reaps FFmpeg, including
disconnects before the first body read. See `test_preview_startup.py`.

## FFmpeg and ffprobe boundary

FFmpeg and ffprobe do not receive provider HTTP(S) URLs. ECM first resolves and
validates the initial redirect chain through the pinned HTTPX path, then gives
the subprocess a tokenized URL on an ephemeral loopback-only relay. The
subprocess protocol allowlist is reduced to `http,tcp,crypto`: HTTP can reach
only opaque loopback relay URLs, while `crypto` is required internally to
decrypt AES-128 HLS segments. Provider URLs and channel bearer credentials
remain in ECM's HTTP client and never appear in subprocess arguments.

The relay streams bounded chunks with downstream backpressure. It rewrites HLS
playlist resource lines and quoted `URI` attributes (segments, child playlists,
keys, and maps) to fresh opaque relay tokens. A response is treated as a
playlist when its URL ends in `.m3u8`, its Content-Type names `mpegurl`, or its
body starts with `#EXTM3U`. The relay reads a playlist as bytes with the same line and
attribute rules as FFmpeg's HLS demuxer, leaves text it does not rewrite
byte-for-byte unchanged, refuses one that contains NUL or other non-whitespace
control characters, and validates the rewritten playlist line by line the way
FFmpeg reads it: anything FFmpeg would fetch must be a relay token, or the
playlist is refused. A token keeps a public media extension so FFmpeg's HLS
segment checks can stay enabled: the provider's own extension when it is a
known media type, otherwise one implied by the resource's playlist role (`.ts`,
`.m4s`, `.mp4` for an `EXT-X-MAP` init section, `.vtt` for segments of a
subtitle rendition, `.m3u8` for child playlists; keys get none). FFmpeg still verifies that the fetched bytes demux as that
type. Every token fetch independently
uses the pinned redirect-safe client. Authorization is retained for the same
normalized origin and stripped for cross-origin resources. Manifests are capped
at 2 MiB and one subprocess relay may register at most 1,024 resources.
Cancellation terminates (and, if needed, kills) the subprocess before closing
active HTTP responses and the relay. Direct HTTP transport streams and HLS
therefore remain supported
without giving FFmpeg a provider-network path.

UDP, RTP, and RTMP remain direct subprocess inputs because they are not HTTP
redirect protocols. ECM validates their literal or resolved destination under
the configured LAN policy immediately before every spawn and retry. Other
direct schemes are rejected. A direct input's protocol allowlist is
`tcp,udp,rtp,rtmp`, so it has no HTTP, TLS or file access.

A direct stream URL that is not strict UTF-8, contains a control character
(C0 or DEL), or starts with a space, is refused before it is parsed: Python's
`urlsplit` drops tab, CR and LF and strips leading control characters and
spaces, while FFmpeg receives the URL as given, so the two would not read the
same URL. After the
address check, a direct UDP or RTP URL is also refused when its query sets one
of FFmpeg's local socket options: `localaddr`, `localport`, `local_port`,
`reuse`, `reuse_socket`, `local_rtpport`, `localrtpport`, `local_rtcpport` or
`localrtcpport` (FFmpeg 8.1.3 `udp` and `rtp` protocols). These choose the
local address or port FFmpeg binds for the input, or let the socket share its
port; ECM never lets a stream URL's query set the local address or port
FFmpeg binds. The check reads the query the way FFmpeg does
(`ff_parse_opts_from_query_string`): from the first `?`, split on `&`, each key
URL-decoded (with `+` as a space) and ending at a decoded NUL, so an encoded
spelling such as `local%61ddr` is refused too. Keys are matched in any letter
case. Source filtering stays available, but a `sources` or `block` value must
be a plain comma-separated list of addresses or host names (letters, digits,
`.`, `:`, `_`, `-`). A direct UDP URL's `fifo_size` (FFmpeg's receive ring
buffer, in 188-byte packets; FFmpeg's default is 28672) must be plain decimal
digits, after the same URL decoding, no larger than 1,000,000 packets (188 MB,
`MAX_UDP_FIFO_SIZE_PACKETS`); any other value, including FFmpeg's expression
and suffix forms such as `10M`, is refused, and the key is matched decoded and
in any letter case (bead `enhancedchannelmanager-vkckc`,
`backend/tests/security/test_udp_fifo_size.py`). An RTP URL's `fifo_size` is
not checked: FFmpeg's RTP protocol ignores it and opens its inner UDP sockets
with `fifo_size=0`. Other options, such as `pkt_size`,
`overrun_nonfatal`, `buffer_size` and `connect`, are unchanged. The refusal is
an ordinary policy refusal: the probe fails before FFmpeg starts, and a preview
answers 403. Bead `enhancedchannelmanager-dragr`;
`backend/tests/security/test_stream_local_socket_options.py` covers each key,
plain and encoded, and, with the image's FFmpeg, measures the bind it would
otherwise make.

ECM never runs FFmpeg in listen mode for a provider-derived URL. No ECM FFmpeg
or ffprobe argv sets a listen option (a convention, checked by code review), and
the stream-probe and stream-preview paths choose their I/O timeout option per
protocol, which `backend/tests/unit/test_stream_probe_io_timeout.py` and
`backend/tests/routers/test_preview_io_timeout.py` enforce.

In the stream-probe paths (metadata probe, resdet frame extraction and
black-screen detection), each input's network I/O is bounded the way its
protocol reads an I/O timeout (`security.stream_outbound.input_io_timeout`,
beads `enhancedchannelmanager-g0zj1`, `enhancedchannelmanager-3b5t2` and
`enhancedchannelmanager-ooi0n`).
Relayed HTTP and UDP inputs get `-timeout`. An RTMP input gets the generic
`-rw_timeout`: for RTMP, `-timeout` is the wait for an incoming connection and
switches FFmpeg into listen mode on the provider's address. An RTP input gets
no input option, because RTP's demuxer opens its URL itself and ffmpeg rejects
the unused option once packets arrive. Its URL carries the timeout instead:
after the address validation above, at the spawn, ECM appends
`timeout=<microseconds>` as the last query parameter. The URL as validated is
kept whole in front of it, so the scheme, host, port, path and any existing
query are unchanged, and the result is re-checked against the validated URL.
FFmpeg's RTP protocol applies the query left to right, URL-decoding each key, so
ECM's `timeout`, being last, is the one in effect. FFmpeg's RTP protocol does
not treat `#` as a fragment, so a direct RTP URL containing one is refused. An
RTP input that is silent from the start therefore ends on FFmpeg's own timeout.
RTP probes bind their control socket to the stream's address: FFmpeg's RTP
protocol opens a second socket on the next port (RTCP), and for a unicast host
ECM appends `localaddr=<host>` just before its `timeout`, so FFmpeg binds both
sockets to the URL's host (bead `enhancedchannelmanager-almrn`). The RTP
demuxer carries `localaddr` into the second open it makes. Multicast
destinations are refused by ECM's address policy (above), so the control-socket
binding applies to unicast RTP. As defence in depth, a multicast group address
would get no `localaddr`, since FFmpeg uses `localaddr` as the interface to
join a group on. The host is copied
into the query as written, so a direct RTP URL whose host is not a plain
address or name (letters, digits, `.`, `:`, `_`, `-`) is refused at the spawn.
A stream URL's own query cannot set `localaddr` (see above), so ECM's value is
the only one. `backend/tests/security/test_rtp_control_socket_bind.py` checks
the URL at each call site and, with the image's FFmpeg, the addresses a live
IPv4 and IPv6 RTP probe binds.
A direct UDP input keeps its `-timeout` option and its URL carries the same
value too, appended last in the same way and with the same re-check: FFmpeg's
UDP protocol applies its URL query after the option, left to right with each
key URL-decoded, so ECM's `timeout`, being last, is the one in effect whatever
the URL's own query says. A direct UDP URL containing `#` is refused for the
same reason as RTP. The probe's
wall-clock bounds around each subprocess are unchanged. The same test module
probes loopback RTMP, RTP and UDP sources with the image's real ffprobe and ffmpeg.

Stream preview's FFmpeg input (transcode and video-only modes) is bounded the
same way, through the same helper, with the relay's own upstream read timeout
(30 s, `PREVIEW_TIMEOUT.read`; bead `enhancedchannelmanager-ia19q`). A preview
also stops its decoder when FFmpeg delivers no output at all for 60 s
(`PREVIEW_IDLE_TIMEOUT_SECONDS`); any output resets it. That bound is on idle
time, not on the preview's length, so a long preview of a live stream runs while
the client stays connected. Passthrough mode streams through ECM's pinned HTTP
client with the same read timeout and runs no FFmpeg.

### Accepted media formats

Every FFmpeg and ffprobe input also carries an FFmpeg format whitelist, so
FFmpeg reads only the media formats ECM measures. A relayed HTTP input may be
HLS, MPEG-TS, MP4 or fragmented MP4, Matroska, FLV, AVI, MPEG program stream,
Ogg, or raw AAC, AC-3, E-AC-3 or MP3, with WebVTT subtitle segments. FFmpeg
applies the list to the demuxers HLS opens for segments and renditions as
well. A direct UDP, RTP or RTMP input may be MPEG-TS, RTP or FLV. Formats whose
demuxers open further resources named inside the input, such as DASH, IMF,
concat scripts and SDP descriptions, are on neither list.

The relay also refuses a DASH or IMF manifest before FFmpeg reads it, with a
readable reason. FFmpeg recognises both from text before the first NUL byte;
the relay checks that text for either manifest's root element within the
bytes it already reads to recognise a playlist (the first chunk of the body),
so streaming is never delayed. A manifest whose root element comes later is
still refused by the format whitelist.

Both refusals have a fixed, readable reason: `Stream manifest refused: DASH and
IMF manifests are not probed` from the relay, and `Stream format not probed`
when FFmpeg refuses a format. They are ECM's input policy, not evidence about
the stream: the probe is saved as `error` and adds no strike. The whitelists,
the refusal, every accepted HTTP shape and direct UDP and RTP MPEG-TS are
exercised with the image's real ffprobe and ffmpeg by
`backend/tests/unit/test_stream_probe_input_formats.py`.

### Probe startup budgets and optional sampling

Metadata and resdet relay acquisition have a wall-clock startup deadline equal
to the configured probe timeout; black-screen acquisition has a separate
30-second deadline. These deadlines include DNS validation and the entire
initial redirect chain, before subprocess spawn. Cancelling a DNS worker stops
awaiting its result; it cannot stop an OS resolver already running in a thread.
That discarded result cannot start a provider request.

Each of these subprocess phases passes finite HTTPX connect/write/pool budgets
of 10 seconds. Metadata and resdet read inactivity budgets are the configured
probe timeout plus 5 seconds; black-screen reads use the sample duration plus
30 seconds. They apply to initial and later HLS resources. Startup and read
budgets are separate from the subprocess's sample/decode limit, so relay
acquisition does not consume the intended sample duration.

Metadata probing shares the existing retry count and delay between retryable
subprocess diagnostics and provider HTTP 500/502/503/504/520 or
connection/read/write drops and remote protocol failures. Each retry closes the
previous relay before waiting, and independently validates a fresh destination.
HTTP 401/403/404, other non-selected statuses, timeouts, policy denials and
cancellations do not trigger retries, including failures of later HLS resources.

The owned validated subprocess input retains typed relay failure provenance for
initial body reads and later segments, keys and nested manifests. Probes settle
relay response handlers and check this state before classifying subprocess exit,
metadata or brightness output (including a zero exit with partial output). A
policy refusal takes precedence over an earlier resource network failure;
nonretryable failures take precedence over transient ones. The loopback error
response remains generic, or aborts an already-started body; preview cleanup does not raise raw
provider exceptions into its streaming response handler. These seams and the
independent startup watchdog assertions are covered by
`test_stream_probe_relay_failures.py`.

Expected optional black-screen HTTP/network/DNS inability returns unknown
(`None`); successful metadata and measured bitrate are saved, the success resets
failure strikes, and the prior black-screen flag is retained. Policy denials,
cancellations, configuration errors and process-spawn errors still propagate.
Nonzero FFmpeg exits discard even nonempty partial brightness samples. Logs use
failure types or numeric exit codes, not provider exception text.

The relay cancels a handler when its local consumer disconnects, including while
the provider is stalled. Only expected downstream reset/broken-pipe writes are
suppressed; upstream errors and cancellation retain their semantics. The handler
closes its initial upstream response/context immediately on completion or quit,
rather than retaining it until the subprocess relay context ends. Regression
coverage in `backend/tests/unit/test_stream_probe_relay_failures.py` uses real
loopback consumers and the real relay with a pinned fake provider transport,
plus isolated in-memory persistence tests.

## Probe failure diagnostics

A failed probe reports its cause without reporting the provider URL. ffmpeg and
ffprobe diagnostics may embed the provider URL and its credentials, so
subprocess text is never copied into logs or persisted state. Exceptions ECM's
own guards raise are classified separately, by exception type rather than by
inspecting the message, and their fixed messages are logged and surfaced in the
probe run report. The run report also groups failures by cause, so a wholesale
guard rejection reads as one named reason rather than an unexplained count.

The only remaining resolution race is on direct UDP, RTP, and RTMP inputs:
their subprocess libraries resolve again after ECM validates the destination.
HTTP(S), including HLS manifests, child playlists, keys, and segments, has no
subprocess-owned provider DNS or redirect window.
