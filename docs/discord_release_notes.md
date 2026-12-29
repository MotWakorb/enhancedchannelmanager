# Discord Formatting Guide

## Release Notes Format
- Use `## 🚀 Title` for the first line of the first post only
- Use `**Bold Text**` for section headers (not `##` or `###`)
- Every section header should include a relevant emoji
- Use `•` (bullet character) for list items. Discord mangles `-` dashes into indented sublists
- Keep each post under 2000 characters
- First post should include `@here`
- No blank line needed between header and first bullet

## Discord Markdown Quirks
- `##` works for headings but only use it for the main title
- `-` as list items causes inconsistent indentation: second and subsequent items get indented as sublists. Always use `•` instead
- `**bold**` works, `*italic*` works, `~~strikethrough~~` works
- ``` for code blocks works
- No support for standard markdown links `[text](url)` in regular messages
- Blank lines between sections help readability

## Example Release Post Structure
```
@everyone

## 🚀 Project vX.Y.Z Released

**🆕 New Feature Name**
• First item
• Second item
• Third item

**🐛 Bug Fixes**
• Fix description one
• Fix description two

**🎨 UI/UX Improvements**
• Improvement one
• Improvement two

**⚙️ Backend**
• Backend change one
• Backend change two
```

## Common Section Emojis
- 🚀 Release title
- 🆕 New features
- 🐛 Bug fixes
- 🎨 UI/UX / CSS / styling
- ⚙️ Backend / infrastructure
- 🧪 Testing
- 📝 Documentation
- ⚡ Performance
- 🔒 Security
- 💥 Breaking changes

---

## Pending release notes (copy-paste to Discord when cutting the release)

### v0.18.2

Posted as four messages, in order.

**Post 1 of 4**

```
@here

## 🚀 ECM v0.18.2 Released

A big one: new Smart Sort scoring, more cloud backup targets, a much tougher security posture, and the images move to Alpine. Please read the upgrade notes in post 4. (1/4)

**🆕 Smart Sort Points**
• New Points mode: signed rules for resolution, bitrate, framerate, codec, M3U priority, audio channels, failures, black screens and more add up to a score, and higher scores sort first
• Priority stays the default, and both setups are kept when you switch
• New "When streams tie" option: keep your current order (now the default) or sort by stream ID

**📺 Channel Pipeline & Event Sync**
• Run an exact selection of rules as one auditable run, or schedule that selection
• New YAML tab, rules that require streams from several providers, and the option to keep provider channel numbers
• Rule date windows now follow your Settings timezone instead of UTC
• Event Sync can keep the master stream first, and Review gains bulk discard
• Rollback and undo are far more dependable: dozens of fixes so a partly failed rollback is listed, can be retried, and never overwrites numbers changed since

**🔎 Probing**
• New Playback Probe scheduled task, and unstable streams can sink in Smart Sort
• Probes measure bitrate and frame rate more accurately, work with more HLS, RTMP and RTP providers, and stop cleanly when cancelled
• Probe errors caused by ECM or Dispatcharr no longer count as strikes, so working streams are not struck out
• Optional resdet estimates a stream's true source resolution

**🔔 Alerts & M3U Digest**
• New ntfy and generic JSON webhook alerts (Home Assistant, n8n and others)
• Choose which alerts each Discord, Telegram, email and ntfy destination gets, with as many Discord and Telegram destinations as you like
• The M3U change digest can be limited to chosen groups and sent to webhooks
```

**Post 2 of 4**

```
**☁️ Backups & Restore**
• Dropbox and OneDrive are now supported cloud backup targets, including OneDrive backups over 250 MB
• Google Drive and WebDAV targets work again; uploads were failing before
• Backups need far less temp space and can no longer fill a volume, and a full disk during a restart or cleanup no longer breaks /config
• Restore is safer: a backup with a bad section is refused instead of silently restoring it empty, and restores no longer bind channels to look-alike logos
• Dozens of fixes to restore, sync and Dispatcharr user, profile and logo handling

**🔌 Dispatcharr, MCP & Stats**
• Dispatcharr 0.35 is supported, and Test Connection warns if ECM's Dispatcharr user is not an admin
• Claude/MCP tools can now rename a channel group, and Settings → MCP → Available Tools lists every tool
• Provider Stream Usage and Top Watched Channels on the Stats tab load much faster on large instances
• Channel and group pages no longer stall on installs with thousands of groups
• Black Screen Scan and bulk probing no longer exhaust ECM's connection to Dispatcharr
• Shutdown now fits inside Docker's 10-second stop window, so a clean stop no longer trips the pipeline circuit breaker
• Edit Mode: Revert to checkpoint no longer writes to Dispatcharr, and group deletes that can only hide a group no longer delete its channels
• M3U Changes and the digest no longer flood after a provider's snapshot is lost
• Errors, alerts and the UI now name accounts, groups and channels instead of showing ID numbers

(2/4)
```

**Post 3 of 4**

```
**🔒 Security Hardening**
• Refresh tokens can no longer be used to sign API requests, and they are refused after a password reset or turning on HTTPS
• Authentication-sensitive actions need the typed confirmation on the server too, and deleting a certificate or user, or applying a sync, asks you to type what you are acting on
• Many more actions are admin-only when authentication is on, including every setting, M3U account changes, tag/normalization/EPG writes, and backup tools
• The MCP service key is limited to the routes its tools use and can no longer change authentication, users or settings, or run tasks it is refused when asking directly
• Outbound connections are checked at every connection, not just on save: Dispatcharr, Emby, Plex, Jellyfin, SMTP, ntfy, webhooks, cloud backup and M3U/EPG reads
• Stream previews and probes refuse a redirect or listed stream that points from the internet to your local network
• Changing a server address (SMTP, media servers, sync targets, M3U accounts) now needs its password or key typed again, so stored secrets are never sent to a new host
• Logs, notifications, journal entries, debug bundles and backups mask many more passwords, tokens, webhook URLs and Xtream Codes credentials
• Backup downloads and retention no longer follow symlinks
• Upload limits per route, and safer handling of imported YAML
• Images no longer ship ECM's test suites, and test data no longer contains real provider logins

**🔐 HTTPS Mode**
• Many more requests are handled correctly in the main process whichever port they arrive on, including pipeline runs and rollbacks
• An MCP request can no longer be replayed on the other port

(3/4)
```

**Post 4 of 4**

```
**♿ UI & Accessibility**
• Stats charts moved to a maintained charting library, and each chart can be reached with the keyboard
• Dozens of fixes to focus handling, dialogs, screen-reader announcements and contrast, including the first-run Authentication Method selector
• Settings is read-only for non-admins, with a notice, and restricted buttons are disabled instead of failing
• Light and high-contrast themes no longer show leftover dark-theme colours

**🐳 Images & Supply Chain**
• ECM and MCP images now run on stable Alpine (previously Debian) and use Alpine's signed FFmpeg, BusyBox and libxml2 packages
• FFmpeg 8.1.4 clears 139 CVEs; pip, librsvg and gosu are gone from the image
• Updated FastAPI, Starlette and Uvicorn, with a daily watch for new Alpine fixes

**⚠️ Upgrade Notes**
• Anyone who reset a password or turned on HTTPS must sign in once after upgrading; older refresh tokens are refused
• ECM's Dispatcharr login must be an admin account
• Non-admin users can no longer change any setting; the same applies to the MCP key
• Stricter outbound rules: local-network streams listed by an internet-hosted M3U account are refused. IPv6 fc00::/7 addresses now follow your Outbound connections choice
• OneDrive targets need a Drive ID; Dropbox now uses a Refresh Token and App Key
• Databases older than v0.16.0 cannot upgrade directly; go through v0.16.0 first
• API clients: channel updates must send a numbering baseline

**⚠️ Known Issues**
• Images still carry upstream Alpine advisories in coreutils, cairo, tar and libxml2, and will pick up fixes when Alpine ships them

(4/4)
```

### v0.17.2

```
@here

## 🚀 ECM v0.17.2

**🆕 Manage ECM through Claude: full Stats v2 coverage**
• 8 new MCP tools so Claude can answer questions about your data: provider performance, per-user watch time, trending & popularity, the activity feed, and channel bandwidth
• "Who's watching channel X?" Claude can now read media-server attribution (Emby/Plex/Jellyfin usernames, client IPs, provider) on active channels
• 124 MCP tools total: the MCP surface now covers the Stats v2 + attribution features that were previously UI-only

**🐛 MCP reliability: a big correctness pass (30+ fixes)**
• Static API-key auth now works across every tool (dedup, add-stream merge modes, and backups were previously rejected)
• Fixed reorder / bulk-commit silently dropping streams from a channel
• get_journal returns entries again; the EPG grid shows real channel names; stream provider/group show names instead of raw IDs
• Channel numbers display as whole numbers (no more "#10440.0"); clearer "nothing to show" messages for probes
• Found and fixed via a live sweep of every MCP tool

**🔒 Security**
• Constant-time comparison for the MCP API key (timing-attack hardening)
• The MCP service key can no longer modify ECM user accounts (clean 403 instead of a 500)

**⚠️ Deprecation (still works, removed in v0.18.0)**
• `ECM_TELEMETRY_EXCLUDE_USERS` is deprecated: the Stats attribution bug it worked around is now fixed, so you no longer need it. If it's set, you'll see a one-time log warning.
```
