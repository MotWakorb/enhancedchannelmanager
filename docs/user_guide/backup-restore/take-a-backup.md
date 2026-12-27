# Take a Backup

> **Status:** Shipped in v0.18.0.

---

## Before you start

Read [Backup & Restore overview](backup-overview.md) to understand what a backup contains and how credentials are handled. In particular, decide before you start whether you need an **encrypted backup** (to carry M3U/EPG credentials for a migration) or whether a standard redacted backup is sufficient.

---

## Option A: Manual backup (on demand)

Use this first when setting up backups, and whenever you want a fresh recovery point before a major change or restore.

1. Go to **Settings → Backup & Restore**.
2. Find the **Configuration Backup** card.
3. Click **Create Configuration Backup**.

ECM builds the artifact in the background via the `dbas_backup` task. A notification appears when the backup completes. The artifact and a `.sha256` sidecar are saved to `/config/backups/` on the ECM host.

This is a **configuration-only** backup. ECM replaces recognized M3U and EPG provider credential fields and credential-bearing URL values, and it removes your ECM login accounts. On a fresh install, you must create an ECM admin account and re-enter every provider credential after restoring it. Operator-authored free text, such as source names and rule notes, may travel verbatim and could contain a secret ECM cannot recognize. Credential-free provider addresses remain. Inspect that content before sharing the artifact outside your control.

If you need provider credentials to travel with the artifact for a migration, use the Encrypted Backup card described below and enable **Include credentials**. ECM accounts do not come back from either artifact: even the encrypted one carries them in the archive, but no current restore path applies them. Restoring either artifact also applies none of ECM's rules or schedules; it applies the Dispatcharr-side configuration, logos, ECM's settings and ECM's alert methods (with their secrets only from the encrypted artifact: see [Alert methods on restore](backup-overview.md#alert-methods-on-restore)). See [What a backup contains](backup-overview.md#what-a-backup-contains-14-categories), and copy the whole `/config` directory when you need everything ECM holds.

### Taking an encrypted backup

If you need credentials (M3U passwords, EPG passwords, SMTP config) to travel with the artifact:

1. Go to **Settings → Backup & Restore**.
2. Find the **Encrypted Backup (Migration)** card.
3. Check the acknowledgement: *"I understand that a lost passphrase means this backup cannot be recovered."*
4. Enter a passphrase of at least 12 characters in the **Passphrase** field, then repeat it in the **Confirm passphrase** field. Write it down somewhere safe before proceeding. ECM never stores the passphrase.
5. Enable **Include credentials** if you want M3U/EPG passwords included in the encrypted artifact.
6. Click **Create Encrypted Backup**.

> **Warning:** A lost passphrase means the encrypted artifact is permanently unrecoverable. There is no reset or recovery path. Store the passphrase in a password manager.

Encrypted backups are always manual. A passphrase cannot be persisted in the task scheduler.

> **Note:** An encrypted artifact is written with the same
> `ecm-backup-<date>_<time>.zip` filename convention as a standard
> backup. Nothing in the filename, the `.sha256` sidecar, or the Saved
> Backups list distinguishes an encrypted artifact from a standard one.
> Record which artifacts are encrypted alongside the passphrase you
> stored for them. The restore flow needs to be told which is which:
> the upload path (**Restore from artifact…**) detects encryption
> automatically and prompts for the passphrase, but the Saved Backups
> path requires you to tick **This backup is encrypted** yourself
> before running the preview. (If you need to check a file by hand,
> `file(1)` reports a standard artifact as `Zip archive data` and an
> encrypted one as plain `data`; the encrypted container starts with
> the magic bytes `ECMBKENC`.)

---

## Option B: Scheduled backup (recurring)

After creating and verifying a manual backup, set up a schedule for ongoing protection. A backup you take by hand only reflects that moment; a schedule keeps a current recovery point on disk. Scheduled backups are always redacted configuration backups because ECM never stores an encryption passphrase in the scheduler. This is the unattended-recovery key strategy: the scheduled artifact deliberately contains no ECM account hashes, live credentials, TLS private keys, or raw uploaded playlists, so it needs no secret key that could be lost with the host. After a restore, keep the destination's existing credentials or re-enter them.

1. Go to **Settings → Scheduled Tasks**.
2. Find the **DBAS Backup** task, or create a new schedule for it.
3. Set the interval (daily is recommended for most operators).
4. Optionally configure a cloud destination to receive the artifact off-host (see [Configure cloud destinations](configure-cloud-destinations.md)).
5. Save the schedule.

To verify the schedule is running, expand **History** on the DBAS Backup task card after the first scheduled fire, or look for the notification the task produces on completion. There is no separate "Task History" destination in Settings; run history lives per-task, behind each card's own History expander.

---

## Where backups are stored

Local backups are saved to `/config/backups/` (under your ECM `CONFIG_DIR`, the same mounted volume as `journal.db`). Filenames follow the pattern:

```
ecm-backup-YYYY-MM-DD_HHMMSS.zip
```

All timestamps are UTC.

The DBAS Backup task writes a `.sha256` sidecar file alongside each DBAS `.zip`, containing the artifact's SHA-256 hash. ECM verifies this hash before a DBAS restore, so do not rename or move the sidecar separately from its `.zip`. A full backup saved by the `create_backup` MCP tool uses the same filename pattern but has no sidecar, and the YAML Backup task's files end in `.yaml`.

ECM creates locally persisted ZIP, YAML, and checksum files with owner-only
permissions (`0600`). Preserve equivalent access controls when copying an
artifact to another filesystem or backup service.

### Listing saved backups

The **Saved Backups** card on **Settings → Backup & Restore** lists every backup file in `/config/backups/`, newest first. Three things write there:

| File | Written by |
|-|-|
| DBAS `.zip` (with a `.sha256` sidecar) | The **DBAS Backup** task: Option A and Option B above, the **Encrypted Backup (Migration)** card, and the `create_dbas_backup` MCP tool. |
| Full backup `.zip` (no sidecar) | The `create_backup` MCP tool. There is currently no way to save a full backup here from the web UI: **Download Full Backup** does not save a copy here; it only downloads one. |
| `.yaml` export | The **YAML Backup** task, when it is scheduled or run. |

Both kinds of `.zip` share the `ecm-backup-<date>_<time>.zip` filename, so the list cannot tell them apart. Each `.zip` row has two restore actions: **Restore as DBAS backup** for a DBAS artifact, and **Restore as legacy full backup** for a full backup. Pick the one that matches how the file was made. Every row has **download** and **delete**; deleting a `.zip` also deletes its `.sha256` sidecar, if it has one. A file in the backups folder that is a symbolic link is not a saved backup: it does not appear in the list, a download or delete of it is refused with a message naming it, and the file it points to is neither served nor deleted. Retention ignores such links too, and does not count them toward the backups it keeps. A `.yaml` row has no restore action, so download it and use **Restore from YAML…**. Take a DBAS backup and open Saved Backups right after, and the new artifact appears in the list (for example, `ecm-backup-2026-08-03_000043.zip · 995.4 KB`).

To download an artifact directly from the card, or to verify one before you need it, see [Verify a backup](verify-a-backup.md#verifying-a-scheduled-backup-proactively).

---

## What happens during a backup

When a backup runs, ECM:

1. Checkpoints the SQLite write-ahead log (`PRAGMA wal_checkpoint(TRUNCATE)`) so `journal.db` is self-contained.
2. Checks free space on every volume it writes to before writing anything: the system temp directory, where it works on a copy of `journal.db`, and the backups directory, where the artifact goes. See [If a backup fails with "Insufficient free disk"](#if-a-backup-fails-with-insufficient-free-disk).
3. Gathers all 12 configuration categories from both ECM's own database and the connected Dispatcharr API, applying credential redaction to every category (non-bypassable). In the same pass it reduces its copy of `journal.db` to the fixed list of configuration tables a standard artifact is allowed to carry, dropping every other table and compacting the file. See [What a standard backup does not carry](backup-overview.md#what-a-standard-backup-does-not-carry).
4. Streams the artifact to a temp file under `/config/`, never buffering the whole artifact in RAM, since logo files can be large.
5. Writes a SHA-256 sidecar next to the `.zip`.
6. Optionally uploads to each configured cloud destination and verifies the upload.
7. Applies the retention policy (prunes old local and cloud copies if a verified-successful backup was produced).
8. Emits a notification with the result.

---

## If a backup fails while removing sensitive data

Removing your accounts, credentials and history from the artifact's copy of `journal.db` is a required step, not a best-effort one. If ECM cannot open that database, cannot read one of its tables, or cannot rewrite it, **the whole backup fails and no artifact is written**. The task reports a failure and the on-demand download returns an error instead of a file.

This is deliberate and it is the safe direction. Earlier builds fell back to including the database untouched, which produced a normal-looking backup that quietly carried everything the redaction was supposed to remove. A backup that fails is visible; one that silently ships your admin password hash is not.

**What to do:**

1. Check ECM's logs for the failure: `docker logs --since 30m ecm-ecm-1 2>&1 | grep BACKUP`. The message names which table or step failed.
2. Confirm `/config/journal.db` is present, readable, and not truncated. A restore that was interrupted, a full disk, or a volume mounted read-only are the usual causes.
3. Confirm free space on the volume holding the system temp directory (`/tmp` unless `TMPDIR` is set). The scrub works on a temporary copy of the database there and needs room for it.
4. Retry the backup once the cause is cleared.

The temporary unscrubbed copy is deleted on the way out of a failed scrub, so a failure does not leave an unredacted database sitting in the container's temp directory. If ECM was killed during the scrub and could not delete it, it deletes the copy the next time it starts.

If the database itself is damaged, restore the most recent good backup before taking a new one.

---

## If a backup fails with "Insufficient free disk"

A backup checks free space before it writes anything, and refuses rather than fill a volume. A full `/config` volume stops ECM from saving anything to its database, and a full temp volume breaks whatever else uses it. The message names the volume, what the backup would put there, how much it needs and how much is free, for example:

```
Insufficient free disk for the backup: it needs about 1530.2 MB free on the volume holding /tmp (temporary copy of the database) and 812.0 MB is free.
```

The scheduled task shows the same text as its result, and **Create backup** and **Save backup** answer with HTTP 507 and that text. Nothing is written.

What a backup needs, by volume:

- **The system temp directory** (`/tmp` unless `TMPDIR` is set): a copy of `journal.db`, the whole file. After the scrub has removed the tables a backup does not carry, the compaction also needs room for what is left, usually a few MB of configuration, in SQLite's temporary directory: `SQLITE_TMPDIR` if set, else `TMPDIR`, else the first of `/var/tmp`, `/usr/tmp` and `/tmp` that exists and ECM can write to. With neither variable set, as in the standard image, that is `/var/tmp`, not `/tmp`, and it can be a different volume (in Kubernetes, `/var/tmp` is usually the container's own filesystem unless you mount something there). That second check runs only then, because only then is the size known; if it refuses, the copy is removed and the message names "SQLite's temporary database for the VACUUM of the backup's journal.db copy". A backup that includes credentials for migration needs only the copy.
- **The backups directory** (`/config/backups`): the artifact, which is at most the database's size after trimming plus the logo files; twice that for an encrypted backup, which holds the plain and encrypted files side by side until it swaps them.
- **Download Full Backup** also writes the ZIP to the system temp directory and sends it from there, so the temp directory needs room for the ZIP as well as the database copy. A full backup saved by the `create_backup` MCP tool writes the ZIP straight into `/config/backups`, under a name ending `.zip.partial` until it is complete; only then does it get its `ecm-backup-<date>_<time>.zip` name and appear in **Saved Backups**. A scheduled or manual DBAS backup does the same; an encrypted one is encrypted into a second `.zip.enc.partial` file, so the unencrypted ZIP never appears under a backup name either. The ZIP is counted as the sizes of `settings.json`, `journal.db` and the uploaded logos, plus a small allowance; the message calls it "temporary backup ZIP" or "the saved backup file". Neither one holds the ZIP in memory, so a large database no longer risks running ECM out of memory.
- **Every volume** keeps 64 MiB free on top. When the temp directory and the backups directory are on the same volume, their needs add up.

"Size after trimming" leaves out space the database has already freed. The temporary copy is the whole file, freed space included, until a VACUUM compacts the database.

**What to do:** free space on the named volume, or point `TMPDIR` at a volume with room (in Kubernetes, give the `emptyDir` behind `/tmp` a larger `sizeLimit` or mount a volume there), then run the backup again. Lowering the M3U snapshot, M3U change-log and client-connection retention settings and running **Database Cleanup** shrinks the database, and so the backup's temporary copy.

If a backup still runs out of space while writing (something else filled the volume meanwhile), it removes its partial files, including the temporary database copy, and fails with "Insufficient free disk: the backup ran out of space while writing to the volume holding ...".

A download's temporary ZIP is removed as soon as it is complete; ECM sends it from the open file, so its space comes back when the download finishes or the browser disconnects. If ECM itself is killed mid-backup (out of memory, the container stopped hard), it can't clean up then, and removes what was left the next time it starts. It removes only its own temporary files (names starting `ecm-backup-journal-`, `ecm-backup-download-`, `ecm-legacy-restore-`, `ecm-restore-dec-` or `ecm-restore-up-`, and unfinished `.zip.partial` or `.zip.enc.partial` backups, owned by the ECM user), never one a backup that is still running holds, and logs `[BACKUP] Removed N stale backup temp file(s)` with the count and size.

---

## If a backup fails with "cannot write safely"

A backup or YAML export can fail with "Backup category '&lt;name&gt;' contains a &lt;type&gt; value that YAML cannot write safely; ECM would refuse to restore it" (for a YAML export, "YAML export section '&lt;name&gt;' ..."). **No artifact or file is written.**

ECM writes every category with a safe YAML writer. Earlier builds used a writer that could save such a value in a form ECM's own restore then rejected, so the backup looked successful and failed only when you needed it. The message names the category and the value's type, never the value. This is a defect in ECM, not in your data: report it with the message and the ECM version. The on-demand YAML export returns a generic server error for this case; the full message is in ECM's logs (`docker logs --since 30m ecm-ecm-1 2>&1 | grep BACKUP`).

---

## Checking backup status

- **Notifications panel**: a success or failure notification is emitted after each backup run.
- **Scheduled Tasks → DBAS Backup → History**: shows the last run time, duration, and outcome for the task. There is no separate "Task History" destination in Settings.
- **Settings → Backup & Restore → Saved Backups**: lists the saved files themselves (DBAS artifacts, full backups and YAML exports), with download and delete actions and, on each `.zip`, restore actions; see [Listing saved backups](#listing-saved-backups) above.

---

## Next steps

- [Verify a backup](verify-a-backup.md): run a dry-run preview to confirm the artifact is restorable before you need it.
- [Configure cloud destinations](configure-cloud-destinations.md): add off-host storage for durability.
- [Restore a backup](restore-a-backup.md): when you need to recover.
