# Restore a Backup

> **Status:** Shipped in v0.18.0.

---

## Before you restore

**Read this section before you click anything.**

1. **Take a fresh backup first.** Before restoring an older artifact onto a running instance, take a fresh backup of the current state. This gives you a way back if the restore does not produce the result you expected.
2. **Run a dry-run preview.** See [Verify a backup](verify-a-backup.md). The dry-run shows you what will change without making any modifications. Review the counts before applying.
3. **Have your passphrase ready.** If the artifact is encrypted, you need the passphrase before the restore can proceed. There is no recovery path for a lost passphrase.

---

## The restore flow

### Step 1: Upload the artifact

1. Go to **Settings → Backup & Restore**.
2. Find the **Restore DBAS Backup** card.
3. Click **Restore from artifact...**. In the **Restore DBAS Backup** dialog, drag your `.zip` backup file onto the drop zone, or click it to browse. From the keyboard, focus starts on the drop zone: press Enter or Space to open the file picker. Tab stays inside the dialog, and Escape closes it and returns you to the button that opened it.

If the artifact is encrypted, ECM detects this automatically (by reading the file's 8-byte magic header) and shows a passphrase prompt. Enter the passphrase before proceeding.

ECM validates the artifact immediately on upload:

- Checks for decompression-bomb characteristics (before decompressing anything).
- Reads and validates `manifest.json`.
- Checks `schema_version`: if the artifact was produced by a newer ECM build, the upload is refused with "Unsupported backup version."
- Verifies each archive member's SHA-256 against the manifest.

If validation fails, ECM shows the error and makes no changes.

ECM checks that you are allowed to restore before it reads any of the upload, and then writes the upload once, straight to `/config/dbas/restore_uploads/`. Nothing goes to the system temp directory (build 0.18.2-0259, bead `enhancedchannelmanager-73cht`). ECM holds a lock on that copy until the restore is done with it, so if ECM is stopped hard mid-upload or mid-restore, it removes the copy the next time it starts instead of leaving it to use up space (bead `enhancedchannelmanager-uzoii`). Before it reads the upload, ECM checks that `/config` has room for the size your browser declared plus 64 MiB, and refuses with HTTP 507 ("Insufficient free disk for the restore ...") if it doesn't. It checks again as the upload arrives, so an upload sent without a declared size is held to the same rule. An encrypted artifact is decrypted into a second copy beside it, so the restore also needs room for that copy. ECM checks for that room before it starts decrypting, and if it's short the restore fails with the same message instead of a passphrase error. If the disk fills up while the decryption is running anyway, the restore reports "Could not decrypt backup: wrong passphrase or corrupted artifact", the same error as a wrong passphrase. That is deliberate: decryption gives one identical error for every failure, so the error never reveals how far a passphrase got. Check free space on `/config` before you suspect the passphrase.

### Step 2: Run a dry-run preview (default)

The **Restore DBAS Backup** dialog selects **Preview (dry run)** by default. It does not apply anything unless you explicitly confirm. After uploading:

1. Leave **Preview (dry run)** selected and click **Run preview**.
2. ECM runs the full importer pipeline in read-only mode against the artifact.
3. The report shows, for each category: **would create / would update / would skip** counts, with reasons for skips.
4. Logo misses are reported as an aggregate count. If logos cannot be matched, the report flags them here.

Before you run the preview, the dialog asks **Channels that already exist here**. **Keep their current guide data, logos, and grouping** is the default and recommended. **Replace their guide data, logos, and grouping with the backup's** discards any guide link or logo you set by hand on those channels, and undo cannot bring it back. To change the choice after a preview, click **Back to options** and run the preview again.

Review the report before applying. A large unexpected "would create" count on an existing instance is a signal to investigate before proceeding.

Uploaded and saved-backup dialogs wait for progress and a report belonging to the
run you requested, including after closing and reopening the dialog. An older
preview does not enable **Apply these changes**. If ECM says **The restore did
not start**, check **Settings → Scheduled Tasks → DBAS Restore → History** before
retrying: another restore may already be running. The start-wait budget begins
after the upload request succeeds, so uploading a large archive does not consume
that budget. These cases are covered by the isolated restore-correlation browser
and hook/modal regression tests.

### Step 3: Apply

If the preview looks correct:

1. Click **Apply these changes**. (In **Restore DBAS Backup** you can instead choose **Apply** before running and click **Apply restore…**, but run the preview first.)
2. The **Apply DBAS Restore** dialog opens. It says this overwrites the current ECM/Dispatcharr configuration with the contents of your backup file, and that this cannot be undone. Type the backup's exact file name, then click **Apply restore**.
3. ECM runs the restore pipeline with live mutations. Live progress is shown for each of the 13 restore stages.

---

## Category restore order

The restore applies categories in a fixed order determined by their dependencies. You cannot change this order:

1. **M3U accounts**: must exist before channels, since channels reference their provider. Each account's profiles are restored right after it; see [M3U account profiles](#m3u-account-profiles).
2. **EPG sources**: must exist before channels, since channels can reference EPG sources.
3. **Channel groups, channel profiles, stream profiles**: must exist before channels, since channels reference them.
4. **User agents, core settings**: applied alongside other config.
5. **Users**: opt-in; see [User restore semantics](#user-restore-semantics).
6. **Channels (with embedded streams)**: applied after all the entities they reference.
7. **Logos**: applied last; references channels and URL mappings.

This ordering is enforced by the restore orchestrator and cannot be reordered via the UI.

---

## How streams are matched to channels

When restoring channels, ECM must attach each channel's archived streams to streams that already exist on the destination Dispatcharr instance. The archive records which stream URLs were assigned to each channel, but stream IDs differ between instances. ECM uses a four-tier matching ladder to find the right stream on the destination:

**Tier 1: Exact URL match.** The archived stream URL matches a destination stream URL exactly (case-sensitive). This is the strongest signal: the same provider is serving the same endpoint. A Tier-1 match is never a false positive.

**Tier 2: Exact name + same provider.** Same display name (after normalization) and same M3U account on both instances. Covers the common case where a provider rotated its stream URLs (token refresh, CDN hostname change) but kept the channel lineup stable.

**Tier 3: Exact normalized name (any provider).** Same normalized display name, regardless of which M3U account or provider the stream comes from. Useful when restoring onto an instance whose M3U account IDs differ from the source.

**Tier 4: Fuzzy name match.** A fuzzy normalized name comparison with a similarity floor (≥60%). Catches minor name drift: quality-tag reordering (`HD` vs `FHD`), punctuation differences, minor wording changes. Used as a last resort before declaring a miss.

**Custom streams match only custom streams.** A custom stream is an address you typed in yourself, so its name says nothing about which provider stream carries the same thing. Tiers 2, 3 and 4 therefore never pair a custom stream from the backup with a provider stream on the destination, or a provider stream with a custom one, even when the names are identical. Tier 1 still matches across the two, because the same address is the same stream. A backup taken with an earlier version does not mark which streams were custom; for those, a stream that belonged to Dispatcharr's built-in `custom` M3U account counts as custom.

**A custom stream that matches nothing is left off the channel.** A backup does not hold stream addresses, so the restore cannot recreate a custom stream, and attaching some other stream would play a different feed. The channel is restored without it, and the report has a note naming the channel and the stream. The report also counts these streams (**custom streams not restored**), and any of them means the restore finishes as **completed with failures**, not **success**, even when the channel still has other streams and plays. Add the custom stream to the channel again in Dispatcharr. If that was the channel's only stream, the channel is also counted as having no playable stream. A preview counts the same streams as ones that would not be restored. Cross-instance sync carries stream addresses, so it recreates a custom stream instead.

**If no tier matches (miss):** The stream is synthesized as a custom-stream entry so the channel is still created and visible. A WARN log entry is recorded and the restore-complete report includes an aggregate logo-miss count (for logos) and stream-miss details (for streams). Misses are a signal to check your M3U account configuration on the destination.

When multiple destination streams match the same tier, the one with the lowest stream ID wins. This tie-break is deterministic. The same inputs always produce the same result.

---

## User restore semantics

This category holds your **Dispatcharr** user accounts. ECM's own accounts are a different thing and are not restored here; see [What a standard backup does not carry](backup-overview.md#what-a-standard-backup-does-not-carry).

Users are **opt-in**. They are not selected by default in the restore modal. This is intentional: user accounts are a privilege surface, so the category is conservative in every direction.

When you opt in to restoring users:

- **The current admin is always preserved.** ECM identifies the account its Dispatcharr credentials authenticate as and skips it, so you cannot lock yourself out via a restore. The check is on the authenticated identity, not on a username from the archive, so a colliding name in the backup cannot get past it.
- **Existing users with matching usernames are skipped, not updated.** An account already on the destination is never overwritten.
- **No password travels with the backup.** Dispatcharr never returns a password or a hash, so there is nothing to carry: a restored account is created with a random password that ECM discards immediately and never records. The account is unusable until you set a password yourself, and the report flags it as needing that.
- **A standard backup does not carry a user's XC password.** Dispatcharr does return the **XC Password** set on a user's form, so a standard backup replaces it with `***REDACTED***`. The restore never writes that placeholder: the account is created with no XC password, and the **Credentials to re-enter** notice names it by username, for example *zz-viewer — XC password (re-enter in Dispatcharr)*. A backup taken before ECM redacted this field still carries the real XC password, and restoring it brings the password back as it was. An encrypted backup with **Include credentials** carries it too.
- **Restored accounts arrive without privileges.** Superuser, staff, and user-level flags in the backup are dropped, and every restored account is created non-privileged. Re-grant what you need by hand.
- **A user's channel-profile limits are re-pointed at the destination's own profiles.** Dispatcharr numbers channel profiles per instance, so the backup's numbering means nothing on the destination. Each limit is translated to the destination's matching profile rather than sent as-is, which used to attach the restored account to whichever profiles happened to hold those numbers. Two things follow if a profile in the backup is missing on the destination. If the account had other profiles that do exist, it is restored with only those, and the report names it so you can re-assign the rest. If **none** of its profiles exist, the account is **not restored at all** and the report says why: Dispatcharr treats a user with no channel profiles as having unrestricted access, so creating it would widen that account's reach rather than restore it. Restore the channel-profile category first, then re-run the user category.

## M3U account profiles

An M3U account's profiles (the extra logins or connection limits you set up under **Manage Account Profiles**) are restored with the account. After each account is created or found on the destination, the restore adds the profiles it is missing and updates the ones it already has. Profiles are matched by name, ignoring letter case and surrounding spaces. The preview lists the same work, in its own **M3U account profiles** row.

- **Extra profiles** come back with their name, connection limit, active setting and URL patterns.
- **The default profile** gets its name and URL patterns from the backup. Its connection limit is the account's own **Max Streams**, which the account restore carries, and Dispatcharr keeps it active.
- **Not restored:** the provider details Dispatcharr caches on a profile (it reads them again on the account's next refresh) and a profile's own expiration date. The account's expiration date is restored with the account.

Some profiles are not restored, and the report names each one by account and profile, for example *Provider / Second login*, with a note saying what to do:

- **The patterns hold the account's login, and the backup does not carry it.** A standard backup replaces the account's own login inside its profiles' patterns with a placeholder (see [M3U account profile patterns](backup-overview.md#what-a-standard-backup-does-not-carry)). The restore fills it in from the login an encrypted backup with **Include credentials** carries (the account's **Username** and **Password**, or the login in its server URL), and from nothing else. When the login is not there, the profile is listed under **URL patterns not restored** and nothing is sent to Dispatcharr. Enter the account's login, then add the profile again.
- **The account already exists here, and the backup does not carry its login.** The restore does not change an existing account's login, so a pattern from the backup would be applied to the login this instance already has. That could send it somewhere else, so the restore writes the backup's patterns to an existing account only when the backup carries the same login, or when the patterns are Dispatcharr's default `^(.*)$` and `$1` or already match. Otherwise the profile is listed under **URL patterns not restored**. Its other settings, such as its connection limit, are still updated.
- **The search pattern is not a valid regular expression**, or a pattern is longer than the 255 characters Dispatcharr stores. Dispatcharr would save it and fail when a stream plays, so ECM checks first. The profile is listed under **Failed reasons** and not sent.
- **Another profile on the account already has the name.** Listed under **Failed reasons**.

A profile that fails does not roll the restore back: the outcome is **completed with failures** and everything else stays. If the restore rolls back for another reason, the profiles it created are removed with their accounts. A profile it updated on an existing account keeps the backup's settings, and a note says so.

---

## What a standard backup cannot restore, and how ECM tells you

A standard (non-encrypted) backup applies ECM's structured credential-redaction rules, so some things simply are not in it to restore. See [What a standard backup does not carry](backup-overview.md#what-a-standard-backup-does-not-carry) for the complete list and the free-text limitation. The two that need action from you after a restore:

- **Provider credentials.** Restored M3U accounts and EPG sources come back with the credential unset rather than wrong, username as well as password. The restore report names each account and field that needs re-entering. See [Step 6 of Migrate to a new install](migrate-to-a-new-install.md#step-6-re-enter-credentials-standard-backup-only).
- **A timezone ECM no longer accepts.** If the backup's **Settings → General → Timezone** is a name ECM would refuse on save (for example `america/chicago` in the wrong case, or `localtime`), the restore sets the timezone to UTC instead and the report says so, naming the archived value. Nothing else in the restore is affected. Choose the timezone again under **Settings → General**. The **Full Backup** and YAML restores do the same and show it as a notice or warning.
- **A saved secret for a server the backup moves.** A standard backup does not carry the SMTP password, the Emby or Jellyfin API key, the Plex token, or the Dispatcharr password or API key, so a restore normally keeps the one this instance already has. If the backup also changes where that secret is sent (the SMTP host, the Emby, Plex or Jellyfin base URL, or, in a Full Backup or YAML restore, the Dispatcharr URL), the restore clears the saved secret instead, so it is never sent to a server you did not enter it for. The report names the service and asks you to enter the secret again under **Settings**. The address is compared the way **Save** compares it: a trailing slash or a path on a base URL is not a change, and a different SMTP host name, even in letter case, is. Restoring a backup of this same instance changes no address, so it keeps every secret and shows no such note. An encrypted backup with **Include credentials** carries the secret and restores it with the new address. The DBAS restore shows this as a note and a credential re-entry row in its report; the **Full Backup** restore shows a notice, and the YAML restore a warning.
- **ECM's own accounts, and the settings that hold credentials.** These live in `journal.db`, which only the **Restore Full Backup** path writes. The **Restore DBAS Backup** flow on this page does not write `journal.db` at all, so it never changes your ECM accounts in either direction.
- **A server address ECM would refuse on Save.** **Save** checks every new Dispatcharr URL and Emby, Plex or Jellyfin base URL against the outbound policy: the address must be `http` or `https`, and its host must not be, or resolve to, an address the policy denies. Metadata and link-local addresses such as `169.254.169.254` are denied in every mode, and loopback and private LAN addresses are denied under **Public internet only**. Every restore now runs the same check, under the outbound policy the restore leaves in place. A backup address that fails it, or that is not plain text (a number, a list, or a YAML `!!binary` value), is not restored: ECM keeps this instance's current address and its saved password, API key or token, and does not take a secret the backup brought for the refused address. It also keeps the login that goes with the address: the Dispatcharr username and authentication method for a refused Dispatcharr URL, and the SMTP username for a refused SMTP host, so the backup's login is never paired with this instance's server. The report names the service, the reason and any login setting it kept, and the rest of the restore goes ahead. An address that passes is restored the way **Save** stores it, scheme and host only. A host that does not resolve right now passes, as on **Save**. Restoring a backup of this same instance changes no address, so nothing is checked and no such note appears. The DBAS restore never changes the Dispatcharr URL, so it checks only the media server base URLs and the SMTP host. In its report, each ECM setting it kept this way that the backup would have changed (the address, its secret and its login) appears in the **ECM settings** row as skipped, with the reason **Server address refused (current setting kept)**.
- **The outbound policy itself.** A restore may make **Where backups can be sent** stricter, never less strict. A backup set to **Public internet only** restored onto an instance set to **Allow your home network** switches it to **Public internet only**. A backup set to **Allow your home network** restored onto an instance set to **Public internet only** leaves **Public internet only** in place, and the report says so; change it under **Settings → Backup & Restore → Where backups can be sent** if you mean to. A value ECM does not recognise is treated the same way. Because the server addresses are checked under the policy the restore leaves, a backup that tightens the policy can also have a LAN address of its own refused.
- **ntfy destinations in a Full Backup restore.** A standard backup carries neither the ntfy topic and access token nor a credential-verifiable destination marker. For an authenticated target, re-enter both values before testing the method. A same-instance unauthenticated target may retain only its local topic when the restored row has the same row ID and method type, its normalized server URL matches, and the local target has no token. Encrypted backups with **Include credentials** retain the configured topic and token.

### Notices after a Full Backup restore

When you restore a **Full Backup (legacy `.zip`)**, or restore from a backup during first-run setup, ECM shows a warning notice for anything the artifact could not carry. The restore-complete panel counts the files that landed; it cannot, by its nature, report what was never there. The notices fill that gap.

There are six. The first two are read from your instance *after* the restore rather than guessed from the artifact, so they describe what actually happened; the last four report a backup value ECM would not write.

| Notice | When you see it | What to do |
|-|-|-|
| **First-run setup required** | The instance ends up with no ECM account, which is the normal outcome of restoring a standard backup onto a fresh instance. | Create your admin account through first-run setup, then sign in. No current backup restore brings accounts back, even an encrypted backup with **Include credentials**. To move accounts to another instance, copy the whole `/config` directory instead. |
| **Re-establish configured surfaces** | Something you had configured before the restore is gone after it, because a standard backup omits credential stores and personal data. It names only what this instance actually lost: cloud storage targets, sync targets, M3U digest settings, or event-sync exclusions. | Re-create the named items. To keep them across a move, copy the whole `/config` directory instead. |
| **Timezone restored as UTC** | The backup's timezone is a name ECM refuses on save (see above), so the restore set the timezone to UTC. The notice names the archived value. | Choose the timezone again under **Settings → General**. |
| **Saved secret cleared** | The backup changes the SMTP host, a media server base URL or the Dispatcharr URL but does not carry its secret, so the restore cleared the saved secret rather than send it to the new address (see above). The notice names the service. | Enter the named password, API key or token again under **Settings**. |
| **Server address not restored** | The backup's Dispatcharr URL or a media server base URL fails the check **Save** makes (see above), so the restore kept the current address, its saved secret and its login. The notice names the service, the reason and any login setting it kept, not the address. | If you meant to use that server, enter its address under **Settings**; **Save** tells you why it is refused. |
| **Outbound policy kept** | The backup's outbound policy is less strict than this instance's, or is a value ECM does not recognise, so the restore kept this instance's policy (see above). | Change it under **Settings → Backup & Restore → Where backups can be sent** if you mean to. |

If you restore onto an instance that already has ECM accounts, those accounts are preserved across the restore and you will not see the first notice. The restore does not sign you out.

### If a Full Backup restore fails

A Full Backup restore that cannot finish puts back what it replaced. The **Restore Full Backup** card, or the **Saved Backups** card if you restored from that list, then shows a red **Restore of *file name* failed** message. It stays there until you try again. Three messages are possible:

- **"Nothing was changed: ECM is still running on your previous configuration."** The restore was undone. Your instance is as it was before you started.
- **"ECM could not confirm that your previous configuration was put back."** The undo itself could not be verified. Restart the ECM container before doing anything else.
- **"Its database was last used by an ECM release older than v0.16.0, and restoring a backup that old is not supported."** The restore was undone and your instance is as it was. A backup from before v0.16.0 cannot be restored on this release directly. Restore it on ECM v0.16.0 first, then upgrade that installation to this release.

In every case the reason is in the ECM log, on the lines that start with `[BACKUP]` or `[DATABASE]`.

A Full Backup restore can also be refused for disk space, with HTTP 507, before it changes anything. ECM writes the backup's files three times before swapping them in: the upload itself into `/config/dbas/restore_uploads/` (see [Step 1](#step-1-upload-the-artifact)), a private copy of each file in the system temp directory (`/tmp` unless `TMPDIR` is set), and a copy beside each file it replaces in `/config`. ECM checks each of those volumes first, with 64 MiB to spare, and the message names the volume and the figures:

```
Insufficient free disk for the restore: it needs about 1530.2 MB free on the volume holding /tmp (staged copy of the backup's files) and 812.0 MB is free. Free space on that volume, then run the restore again.
```

If a volume fills up anyway while the restore is writing, ECM removes its partial files and says "the restore ran out of space while writing to the volume holding ... Nothing was changed: ECM is still running on your previous configuration." Free space on the named volume, then try again.

A Full Backup taken with **Download Full Backup**, or saved by the `create_backup` MCP tool, on v0.18.1 or later could not be restored until v0.18.2-0224. ECM misread the missing Journal history (a Full Backup leaves it out on purpose) as a damaged database, undid the restore, and reported HTTP 500. Those backups are not damaged, and they restore on v0.18.2-0224 or later.

---

## Rollback and partial-state recovery

If a restore fails mid-run (a network error, a Dispatcharr API error, or a validation failure on a specific category), ECM runs a **compensating rollback**:

1. Every entity that was created during the current restore run is tracked in a durable on-disk ledger (written to `/config/dbas/restore_ledger_<id>.json`).
2. On failure, ECM issues delete requests for those entities in reverse creation order (logos first, then channels, then the groups and profiles they referenced, then M3U accounts and EPG sources). Reverse order ensures a parent entity is never deleted before the children that reference it are gone.
3. A delete that returns 404 (already gone) is counted as success. The rollback is idempotent.

The restore-complete screen reports one of three outcomes:

| Outcome | What happened |
|-|-|
| **Success** | All selected categories applied cleanly. No failures, no rollback needed. |
| **Restore failed, state rolled back** | One or more categories failed; the compensating rollback deleted all entities created in this run. The instance is back to its pre-restore state. |
| **Restore failed, rollback incomplete** | A failure occurred AND the rollback could not delete one or more entities (a non-404 error on a delete). The instance is in a partially modified state. The report shows which entities remain and their IDs so you can clean them up manually. |

**If you see "rollback incomplete":** Check the Dispatcharr API is reachable and that your admin credentials are valid. Look at the entity IDs listed in the report and delete them manually via the Dispatcharr UI. Then re-attempt the restore from scratch.

---

## Restoring from a saved local backup

If you want to restore a backup that is already stored locally (not re-uploading from your workstation):

1. Go to **Settings → Backup & Restore → Saved Backups**.
2. Find the `.zip` backup you want.
3. Click the **Restore as DBAS backup** action on its row (the restore icon; its tooltip reads "v0.18.0+ format, dry-run first"). The **Restore Saved DBAS Backup** dialog opens against the saved file. The row's other restore icon, **Restore as legacy full backup**, is the Full Backup restore, not this flow. It restores the `.zip` that **Download Full Backup** and the `create_backup` MCP tool write today: ECM's own settings and database, including its rules and task schedules, replaced in one step with no preview. A Full Backup taken on this build restores on this build or a later one. See [If a Full Backup restore fails](#if-a-full-backup-restore-fails).
4. If the backup is encrypted, tick **This backup is encrypted** and enter its passphrase.
5. Click **Run preview**. This is a dry run: nothing is written yet. Review the report.
6. Click **Apply these changes**. The **Apply DBAS Restore** confirmation asks you to type the backup's file name; type it and click **Apply restore**.

You can also use the `restore_dbas_backup_saved` MCP tool with the filename.

This is the same restore flow as uploading. It runs through the same validation, dry-run, and apply pipeline. The saved file is not deleted by a restore.

Before the restore starts, ECM copies the saved file into a private snapshot under `/config/dbas/restore_uploads/` and restores from that copy, so the saved file can't be swapped out mid-restore. This is also why a few restore requests can be refused before anything runs:

- **Saved backups over 2 GiB are refused** with "Saved backup is too large" (HTTP 413). This is the same 2 GiB limit an uploaded artifact has.
- **One restore at a time.** While a restore (preview or apply) is running, another one is refused with "Task is already running" (HTTP 409). A second saved restore sent while the first one's snapshot is still being copied is refused with "A saved restore is already being prepared" (HTTP 409). Wait for the running restore to finish, then try again.
- **Not enough disk space.** If the config volume doesn't have room for the copy plus 64 MiB of headroom, the request is refused with HTTP 507. Free space on `/config`, then retry. An encrypted backup also needs room for its decrypted copy while the restore runs.

On a brand-new install, the server-side backups directory (`/config/backups`) does not exist until ECM has written its first backup, so a freshly rebuilt instance shows an empty Saved Backups list. Restoring an artifact you are holding on your own machine doesn't depend on that directory. Use **Restore from artifact…** (upload) instead.

---

## Logo misses after restore

If logos could not be matched during restore, the restore-complete screen shows a **red banner** with the aggregate miss count. This is a warning, not a failure: channels are still created and functional, but their logos may be absent or using placeholder images.

Causes of logo misses:
- The backup was taken on an instance with locally uploaded logos that do not exist on the destination.
- The logo URL mapping points to a URL that is no longer reachable.

To resolve: re-upload the missing logos manually in **Settings → Channels**, or re-run a channel EPG logo match if the EPG carries logos.

### Logos reported as "Source logo unavailable"

A logo whose URL is neither an absolute `http(s)` address nor a Dispatcharr `/data` path (for example a relative provider path copied from an EPG icon) has no image the source Dispatcharr could serve. See [Logos Dispatcharr cannot serve](backup-overview.md#logos-dispatcharr-cannot-serve). The restore doesn't recreate these logos, because a logo row whose image always fails to load is worse than no row. They aren't logo misses, so they don't raise the red banner or change the outcome. They appear in the **Logos** row as skipped, with the reason **Source logo unavailable (not served by Dispatcharr)**, and the restore summary line names the count. Each of those rows lists the channels that used the logo ("Used by: …"). A channel the restore creates gets no logo. A channel that already exists on the destination keeps the logo it already has, so after a restore or an overwrite-mode cross-instance sync it can show a logo that the source shows without one. Use the channel list in the row to find those channels. The dry run reports the same logos the same way.

### EPG sources reported as "URL refused"

The restore checks each archived EPG source URL the way saving an EPG source does: only `http://` and `https://` URLs are accepted. A source whose URL uses any other scheme (for example `file://` or `gopher://`) is not restored, because Dispatcharr would fetch that URL. It appears in the **EPG sources** row as skipped, with the reason **URL refused (not http or https)**, and a restore note names the source. The rest of the restore still applies. Add the source again in the EPG Manager with an `http(s)` URL. A section restore from a YAML export does the same and lists the source in its warnings. When the source already exists on the destination, the existing source is left as it is.

### Alert methods reported as "Destination refused"

A webhook or ntfy alert method is checked against this install's outbound address policy, the same check as saving it. If the policy refuses its destination (for example, the backup came from an install that allowed LAN addresses and this one is set to public only), or its host does not resolve, that alert method is not restored. It appears in the **Alert methods** row as skipped, with the reason **Destination refused (outbound address policy)**, and a restore note names the method. The note does not show the address. The rest of the restore still applies. Add the alert method again under **Settings > Notification Settings > Alert Methods** once its address is allowed. An alert method whose settings are invalid on any install, such as a URL that is not `http(s)`, still fails the restore as before.

### Credentials to re-enter

When a backup was made without credentials, or a restore had to clear a saved secret, the restore summary shows a notice with a key icon above the outcome banner. It appears on the preview and on the result, and not at all when no credential needs re-entering.

**The headline** counts the items. In the result it reads *"1 account needs credentials re-entered before it will work"* or *"3 accounts need credentials re-entered before they will work"*. In a preview it reads *"3 accounts will need credentials re-entered after this restore"*. It says **account** when every item is a Dispatcharr M3U account or EPG source, and **item** when any row comes from ECM's own settings or alert methods.

**Each row** reads *name — credentials (re-enter in place)*. For example: *webhook alert method 'Home Assistant' — Authorization header (re-enter in ECM Settings, under Alert Methods)*. The row names each credential as the page where you enter it does, and says where that page is:

| The row is for | Re-enter in | Credentials are named like |
|-|-|-|
| An ECM setting, such as the SMTP password or a media-server key | **ECM Settings** | **Dispatcharr password**, **Dispatcharr API key**, **SMTP password**, **SMTP username**, **MCP API key**, **Emby API key**, **Jellyfin API key**, **Plex token**, **Discord webhook URL**, **Telegram bot token**, **Telegram chat ID** |
| An alert method | **ECM Settings, under Alert Methods** | **Password**, **Username**, **Bot token**, **Chat ID**, **Webhook URL**, **API key**, **Access token**, **Topic**, **Server URL**, **Recipients**; a Discord method's name field is **Post as**; a webhook header value is its header's name followed by **header**, for example **Authorization header** |
| An M3U account or EPG source | **Dispatcharr** | **Password**, **Username**, **URL**, **Server URL**, **API key** |
| A Dispatcharr user, named by its username | **Dispatcharr** | **XC password** |

The ECM settings rows are named *ECM settings: &lt;what the backup changed&gt; changed by this backup*, for example *ECM settings: Emby base URL changed by this backup*. They appear when a backup moves a server address (SMTP host, Emby, Plex or Jellyfin base URL) without carrying the secret for it. See [A saved secret for a server the backup moves](#what-a-standard-backup-cannot-restore-and-how-ecm-tells-you).

A credential in the backup that no screen lets you enter, such as the copy of a provider's login reply that Dispatcharr stores on an M3U account profile, is not listed: Dispatcharr rewrites it on the account's next refresh.

### The Notes list

Below the outcome banner, the summary shows a **Notes** list: one line for each thing the restore did or could not do that the category counts do not say. It appears on the preview and on the result, and it is left out when there are no notes. Each note is a plain sentence that names the item, never an internal ID.

Two kinds of note are shown elsewhere, not in this list. When pre-flight refuses a backup, the reasons appear in the red **Restore not run: pre-flight refused this backup** banner (**Preview not run** for a preview). When ECM could not read the destination, the reason appears in the red **Restore incomplete: the destination could not be read safely** banner (**Preview incomplete** for a preview). A restore that failed and could not be fully rolled back shows its notes under **Manual cleanup required** instead of **Notes**.

Notes you can meet, with the wording as ECM shows it (text in &lt;angle brackets&gt; is filled in):

| Note | What it means |
|-|-|
| *The restore was not confirmed, so it ran as a preview: nothing was changed, and the counts show what it would do.* | The request did not confirm the apply. Nothing was written. |
| *&lt;n&gt; &lt;category&gt; could not be restored. The rest of the restore was applied and nothing was rolled back.* | A category that does not roll the restore back (users, logos or upcoming recordings) had failures. The other categories stand. Expand the category's **Failed reasons**. |
| *The restore stopped at &lt;category&gt; because one &lt;item&gt; could not be restored, so ECM removed what this restore had created.* | A failure in a category that does roll back. The next note says how the removal went. |
| *&lt;n&gt; item(s) this restore created was/were removed.* | The rollback finished. |
| *&lt;n&gt; item(s) this restore created could not be removed. Remove it/them by hand in Dispatcharr.* | The rollback did not finish. Remove the leftovers yourself. |
| *&lt;n&gt; Dispatcharr setting(s) this restore changed was/were not undone: a settings change cannot be rolled back, so it stays/they stay as restored.* | Dispatcharr settings applied before a failure stay applied. |
| *This restore failed because the backup has Dispatcharr settings this destination does not have, so retrying the same restore will fail the same way. Leave Dispatcharr settings out of the restore, or restore to a destination whose Dispatcharr version has those settings.* | A retry will not help; change what you restore. |
| *&lt;n&gt; existing M3U account profile(s) this restore changed was/were not undone, so it keeps/they keep the backup's settings.* | Profiles updated on an existing account before a failure stay updated. Profiles the restore created were removed. |
| *M3U account '&lt;account&gt;', profile '&lt;profile&gt;': its URL patterns hold the account's login, which this backup does not carry, so the profile was not added. …* | Enter the account's login, then set the profile up again. On the default profile, or one that already exists, it reads *its URL patterns were not changed*. A preview says *will not be*. See [M3U account profiles](#m3u-account-profiles). |
| *M3U account '&lt;account&gt;', profile '&lt;profile&gt;': the account already exists here with a login this backup does not carry, and the backup's URL patterns would be applied to that login, so the profile was not added. …* | Check the patterns, then set them up on the account in Dispatcharr. |
| *M3U account '&lt;account&gt;', profile '&lt;profile&gt;': its search pattern is not a valid regular expression, so the profile was not added. …* | Fix the pattern and add the profile again. |
| *The group and auto channel sync settings were applied to &lt;n&gt; M3U account(s).* | The M3U accounts' group and auto channel sync settings were applied after the accounts were created. |
| *Applying the M3U accounts' group and auto channel sync settings failed; the restored items are intact. Check each restored M3U account's group settings.* | Open each restored M3U account and check its group settings. |
| *Matching the restored channels to their provider streams failed. Check that each restored channel has a playable stream.* | Check the restored channels for a playable stream. |
| *&lt;n&gt; channel(s) need a real stream attached, &lt;m&gt; of which have NO playable stream at all and cannot play. Attach a real stream to each channel the restore lists as needing one.* | The restore lists those channels in its own notice. |
| *Channel '&lt;name&gt;' was given the stream whose name is closest to the backup's '&lt;stream&gt;', not an exact match. Check that it is the right stream.* | A stream was matched by name similarity. Verify it. |
| *Channel '&lt;name&gt;' already existed, so its streams were put in the backup's order.* (or *were replaced with the backup's &lt;n&gt; stream(s), in the backup's order*) | The restore changed the stream list of an existing channel. |
| *Channel '&lt;name&gt;' was restored without its custom stream '&lt;stream&gt;'. A backup does not hold stream addresses, so a custom stream can only be reused when this install already has a custom stream of that name. Add it to the channel again.* | See [How streams are matched to channels](#how-streams-are-matched-to-channels). Add the custom stream to the channel in Dispatcharr. |
| *channel profile '&lt;name&gt;' was not restored on this destination, so its channel selection could not be re-applied.* | Re-apply that profile's channel selection yourself. |
| *The &lt;type&gt; alert method '&lt;name&gt;' was not restored: its &lt;server or webhook&gt; URL is refused by the outbound address policy. Add it again under Settings > Notification Settings > Alert Methods once that address is allowed.* | See [Alert methods reported as "Destination refused"](#alert-methods-reported-as-destination-refused). In a preview it reads *would not be restored*. When the host does not resolve, it reads *its &lt;server or webhook&gt; host could not be resolved* instead. |
| *This backup changes the &lt;Emby base URL, for example&gt; but does not carry the &lt;Emby API key&gt;, so the restore cleared the saved &lt;Emby API key&gt; instead of sending it to the new address. Enter the &lt;Emby API key&gt; again in Settings.* | A saved secret was cleared because the backup moves its server. A preview says *would clear*. |
| *This backup turns off SMTP encryption (Security: None) but does not carry the &lt;SMTP password&gt;, so the restore cleared the saved &lt;SMTP password&gt; instead of sending it unencrypted. Enter the &lt;SMTP password&gt; again in Settings.* | The same, for the SMTP Security setting. |
| *This backup was taken before Discord and Telegram moved to Alert Methods. A standard backup does not carry the &lt;Discord webhook or Telegram bot&gt;'s secret, and this instance has no destination of that type to keep. If the backed-up instance used one, add it again under Settings > Notification Settings > Alert Methods.* | Add the destination again if you used it. |
| *ECM settings: the backup's timezone &lt;value&gt; is not a timezone this version accepts, so the timezone was restored as UTC. …* | The note ends *Choose one under Settings > General.* |
| *&lt;EPG source&gt;: EPG data download did not finish within the bounded wait; channel EPG matching may be incomplete.* | Check that source's guide data and channel links after its next refresh. |

### How a logo is matched to one the destination already has

Before uploading a logo, the restore checks whether the destination already has it. A matched logo is not uploaded again, and its channels are bound to the existing one. The restore tries these rules in order. For each logo, the first rule that finds any candidate decides, so a weaker match never overrides a stronger one:

1. **The same web address.** The archived logo's `http(s)` URL is exactly the URL of a destination logo.
2. **The same path.** The archived logo's URL is exactly a destination logo's non-web path (such as `/data/logos/espn.png`), and the names agree. Dispatcharr stores uploads by filename, so two installs can have the same path holding different images; the name check keeps those apart.
3. **A file an earlier restore or sync uploaded.** A destination logo with the same name whose file sits directly in Dispatcharr's `/data/logos/` folder and is the archived filename with the logo's code added, such as `/data/logos/logo-7.png` or `/data/logos/logo-7-2.png` for logo 7's `logo.png` (see below). If there are several such copies, the one with the lowest id is reused.
4. **The same name and the same filename.**
5. **The same name.** Or the same filename, but only where one of the two logos has no name: a filename shared by two logos with different names, such as ESPN's `logo.png` and Fox's `logo.png`, is not a match.

The first rule matches on its own. Rules 2, 4 and 5 match only when exactly one destination logo fits, and rules 2 to 5 only when no other logo in the backup picks that same one. A logo with its own `http(s)` URL is never matched by rules 2 to 5 to a destination logo at a different `http(s)` URL: it is re-created from its own address, and the next restore or sync matches it by that address while the address stays the same.

Names ignore case. Filenames are compared by the last part of the URL, so a provider's `teams/a/logo.png` and `teams/b/logo.png` share the filename `logo.png`.

When several destination logos fit, the restore does not guess. The logo is treated as new: it is uploaded (or re-created from its web address), so its channels get the archived image rather than an unrelated one that happens to share a name or filename. The **Logos** row shows a note with the count, and the restore summary line names it. This is informational: it doesn't raise the red banner or change the outcome. The dry run reports the same count. The cost is that the destination can end up with a second copy of a logo it already had under a shared name.

An uploaded file never takes a filename the destination already uses. If `logo.png` is taken, the upload is named `logo-<code>.png`, or `logo-<code>-2.png` and so on if that is taken too, so an existing logo's file is never replaced. The code is the source logo id. A logo with no source logo id (a file in ECM's own logo folder the backup could not link to one) gets a short code derived from its place in that folder instead, such as `logo-r1a2b3c4d.png`; a restore and a sync of the same file use the same code. A later restore or sync finds that file under rule 3 and does not upload the logo again, as long as the logo keeps its name and its file stays where Dispatcharr stored it.

---

## Next steps

- [Troubleshoot a restore](troubleshoot-restore.md): if the restore produced unexpected results.
- [Migrate to a new install](migrate-to-a-new-install.md): the full end-to-end migration walkthrough.
