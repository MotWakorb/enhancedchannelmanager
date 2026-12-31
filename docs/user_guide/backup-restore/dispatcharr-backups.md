# Dispatcharr Backups

ECM can work with two different kinds of backup. They are not interchangeable,
and each one restores in a different place.

| | ECM backup (DBAS) | Dispatcharr backup |
|-|-|-|
| Made by | ECM (Settings > Backup & Restore, scheduled backups) | Dispatcharr, on its own disk |
| What it holds | The configuration ECM manages, in Dispatcharr and in ECM: M3U accounts, EPG sources, channels, profiles, ECM settings, alert methods, logos | A full dump of Dispatcharr's own database: everything in Dispatcharr, including what ECM never touches (viewer history, task state, plugin data). Nothing of ECM's own |
| Provider logins | Removed by default; carried only in an encrypted backup with **Include credentials** | **Always included, in plain form.** Treat the file as a secret |
| Where it is kept | ECM's `/config/backups/`, optionally uploaded to a cloud destination | Dispatcharr's own backup folder. ECM keeps no copy |
| How you restore it | In ECM: Settings > Backup & Restore > Restore DBAS Backup, with a preview first | **In Dispatcharr, never in ECM**: Dispatcharr's Settings > Backups |
| Good for | Moving a configuration to a new install, restoring selected categories, recovering ECM's view of things | Putting Dispatcharr back exactly as it was before something went wrong |

Requires Dispatcharr 0.15 or later. On an older Dispatcharr the **Dispatcharr
Backups** card says so and its controls are disabled, and the protective
backups below cannot be taken (see [When the backup fails](#when-the-backup-fails)).

---

## The Dispatcharr Backups card

Settings > Backup & Restore > **Dispatcharr Backups** lists Dispatcharr's
backups, newest first, with the size, the time, and where each came from:

- **Automatic, before a DBAS restore** or **Automatic, before a bulk channel
  edit**: taken by ECM to protect a risky operation (below).
- **Taken from ECM**: taken with **Take a Dispatcharr backup now**.
- **Not taken by ECM**: made by Dispatcharr's own schedule or by someone in
  Dispatcharr's UI.

**Take a Dispatcharr backup now** asks Dispatcharr to take one and follows it
until Dispatcharr reports it finished.

**Download** streams the file through ECM to your browser. ECM keeps no copy,
and no Dispatcharr download token is ever handed to the browser. Only a
signed-in administrator can download a backup, and MCP (Claude) never can.
Each download is written to the [Journal](../journal/index.md).

You cannot restore, upload, delete or schedule a Dispatcharr backup from ECM.
Do those in Dispatcharr.

---

## The backup ECM takes before a risky operation

ECM asks Dispatcharr for a backup, and waits for Dispatcharr to report it
finished, **before**:

- **applying a DBAS restore** (from an uploaded artifact or a saved one). A
  preview (dry run) changes nothing and takes no backup.
- **a bulk channel edit touching 50 or more channels**: Apply All in Edit
  Mode, and the MCP tools `bulk_commit_channels` and `build_channel_lineup`.
  One Apply All takes one backup, however many requests it is split into.

Nothing is changed until the backup has finished. The wait is bounded (240
seconds); a backup that is not finished by then counts as failed.

Not covered, by design: single-channel edits, channel number assignment,
merging duplicates, clearing auto-created channels, normalization applied to
channels, profile assignment, CSV import, deleting a group or an M3U account,
Channel Pipeline runs (which keep their own snapshot and rollback), and the
legacy YAML restore. Take a backup with **Take a Dispatcharr backup now** first
if you want one.

### When the backup fails

If the backup cannot be taken (Dispatcharr is unreachable, the ECM account in
Dispatcharr is not an admin, Dispatcharr's backup task fails, or Dispatcharr is
older than 0.15), **the operation is not started** and ECM tells you why.
Nothing has been changed and your staged edits are still staged.

You then choose:

- fix the cause and try again, or
- **Apply without a Dispatcharr backup** (Edit Mode) or **Restore without a
  Dispatcharr backup** (DBAS restore). This goes ahead with nothing to fall
  back on. It is written to the Journal as `backup_skipped`, with who made the
  choice.

ECM never skips the backup on its own.

### How many ECM keeps

ECM keeps the newest **5** backups it took automatically and deletes older ones
of those. It deletes only backups it recorded taking itself, never a backup
taken from the card, by Dispatcharr's schedule or by anyone else. Each
deletion is written to the Journal.

!!! warning "Dispatcharr's own schedule keeps only 3"
    Dispatcharr ships with its own scheduled backup turned **on** (daily at
    03:00) with a retention of **3**. Each time that schedule runs, Dispatcharr
    deletes every backup beyond its newest 3, **including the ones ECM took**.
    So on a default Dispatcharr you will usually find at most 3 backups, not
    ECM's 5. To keep more, raise the retention (or turn off the schedule) in
    Dispatcharr's Settings > Backups.

---

## Recovering with a Dispatcharr backup

Use this when a bulk edit or a restore left Dispatcharr in a state you want to
undo completely.

1. In ECM, open Settings > Backup & Restore > **Dispatcharr Backups** and find
   the backup taken just before the operation (it says **Automatic, before
   ...** and its time is just before the change). Or check the Journal,
   category **Dispatcharr Backup**, action `create`, which names the file.
2. You do not need to download it if Dispatcharr still has it. To restore on a
   different Dispatcharr, **Download** it first.
3. In **Dispatcharr** (not ECM), open Settings > Backups.
    - If the backup is listed there, use its **Restore** action.
    - On another Dispatcharr, **Upload** the downloaded file first, then
      **Restore** it.
4. Dispatcharr replaces its whole database with the backup's contents. Wait for
   it to finish, then reload ECM. ECM reads the restored channels, streams and
   groups from Dispatcharr as usual.

A Dispatcharr restore does not change anything in ECM itself (ECM's rules,
settings, journal). To roll those back as well, restore an ECM backup.

## Recovering with an ECM (DBAS) backup

See [Restore a Backup](restore-a-backup.md). Run the preview first. The apply
takes a Dispatcharr backup before it changes anything, so you can still undo the
restore itself with the steps above.
