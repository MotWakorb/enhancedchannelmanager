# Scheduled Tasks

Scheduled Tasks, under **Upkeep** in the Settings navigation, lists
every recurring job ECM can run and gives each one the same set of
controls: a status badge, Run Now, Edit, and an expandable History
panel. ECM ships 18 tasks: EPG Refresh, M3U Refresh, M3U Change Monitor,
Database Cleanup, Stream Probe, M3U Change Digest, Popularity
Calculation, Auto-Create Channels, Dummy EPG Refresh, Re-probe Failed
Streams, Struck Stream Cleanup, Black Screen Scan, Playback Probe, YAML
Backup, Stats v2 Rollup & Prune, DBAS Backup, DBAS Restore, and Journal
Noise Purge. Because every task shares the same card layout, the tasks
below are generic. They apply to whichever task you're looking at.

![One task's card, expanded to its default view: an enabled badge, Run Now, Edit, and History controls across the top, and the Schedule / Last Run / Next Run / Status row underneath.](../../images/user_guide/settings/3-scheduled-tasks-task-card.png)

## Common tasks

### Run a task immediately, without waiting for its schedule

1. Go to **Settings → Scheduled Tasks**.
2. On the task's card, click **Run Now**.

**Result:** The task's **Status** changes from Idle while it runs. **Last
Run** updates once it completes. Some tasks (Stream Probe) don't expose Run
Now here. Trigger those from their own page instead.

### Change how often a task runs, or turn it off

1. Go to **Settings → Scheduled Tasks**.
2. On the task's card, click **Edit**.
3. Adjust the schedule, or disable the task entirely.
4. Save.

**Result:** The card's status badge and **Schedule**/**Next Run** fields
update to reflect the change. A disabled task shows a paused-circle badge
and **Next Run: Disabled**.

### Run the full Channel Pipeline on a schedule

When adding or editing a Channel Pipeline schedule, check **Run all enabled
rules** to run the full pipeline independently of M3U refresh. Rules do not need
**Run on refresh** checked. Disabled rules and rules outside their active date
windows remain excluded. **Run Now** for that schedule uses the same broad scope
as its due execution.

Leave the option unchecked and select rules to retain exact selected scope:
every selected rule must remain runnable, and stale selections fail rather than
falling back to all rules. Selected runs retain their existing ordering behavior.

The built-in 60-second poll and existing schedules without parameters remain
refresh-only. They consume completed M3U refreshes and apply the existing
refresh opt-ins and circuit breaker. Upgrading does not convert them into
every-minute full pipeline runs. To convert an existing operator schedule,
explicitly check **Run all enabled rules** and save; keep the built-in poll
separate if you also want refresh-triggered execution.

### Probe selected groups without changing stream order

When adding or editing a **Stream Probe** schedule, select the channel groups
to probe and turn off **Allow stream reordering**. The probe still saves fresh
resolution, bitrate, codec, and health metadata, but that run leaves each
channel's stream order unchanged. Other schedules keep their own setting.

Leaving the option on preserves the existing behavior: the schedule follows
the global auto-reorder setting under **Settings → Maintenance**. It does not
turn reordering on when that global setting is off.

### Check whether a task's last few runs succeeded

1. Go to **Settings → Scheduled Tasks**.
2. On the task's card, click **History**.

**Result:** The panel expands to show recent runs with their outcome. Use
this before assuming a task is broken. **Last Run: Never** on a
manual-only task just means nobody has run it yet, not that it's failing.

## Reference: what each task does

| Task | Purpose |
|-|-|
| EPG Refresh | Refresh EPG data from configured sources. |
| M3U Refresh | Refresh M3U playlists from providers. |
| M3U Change Monitor | Watch M3U playlists for external changes. |
| Database Cleanup | Clean up old probe history, task execution history, and journal entries. The journal entries a Channel Pipeline rollback retry needs are kept until that rollback finishes. See [Database Cleanup retention](#database-cleanup-retention) for what each window keeps. |
| Stream Probe | Probe streams to collect metadata (resolution, bitrate, codecs). See [Maintenance](maintenance.md) for the probing settings themselves. |
| M3U Change Digest | Send the email/Discord digest configured on [M3U Change Digest](m3u-digest.md). |
| Popularity Calculation | Calculate channel popularity rankings from watch history. |
| Auto-Create Channels | Automatically create channels from streams based on your Channel Pipeline rules. |
| Dummy EPG Refresh | Regenerate ECM's dummy EPG data and refresh it in Dispatcharr. |
| Re-probe Failed Streams | Re-probe only streams that previously failed, timed out or hit an ECM-side error (status `error`, see [Maintenance](maintenance.md#strike-rule)). |
| Struck Stream Cleanup | Remove struck-out streams from channels. See [Maintenance](maintenance.md#strike-rule) for the strike threshold. |
| Black Screen Scan | Scan already-probed streams for black screens without re-probing them. The scan works through at most 10 streams at a time overall, and per M3U account at most its concurrency setting (3 by default, up to 10; at most 5 per account when several accounts are scanned), counting streams still waiting for a free provider connection, so a large library cannot flood ECM's connection to Dispatcharr. When a stream's wait runs out because the provider account itself is full (viewers on it, a full tuner, or rate-limit backoff), the scan stops waiting on that account and defers its remaining streams that cannot start straight away, so a full account delays the scan by about one wait, not one wait per stream. Several full accounts can delay it by about one wait per group of full accounts whose waiting streams fill the 10 places. Waits that run out on ECM's own probe limits, or because Dispatcharr's status could not be read, do not count as a full account. The scan owns the stream prober while it runs, so it never runs beside a stream probe or Playback Probe; the probe **Cancel** action stops it. |
| Playback Probe | Play the lead stream of your most-watched channels for a few minutes each, one at a time. Counts in-place reconnects (ffmpeg `Will reconnect at` with a non-zero offset) and failed starts; timestamp discontinuities are recorded for information only. Only HTTP(S) streams are sampled: reconnect counting relies on ffmpeg's HTTP reconnect handling, so UDP, RTP and RTMP streams are skipped (`unsupported_transport`, counted in the run result) and are never marked unstable. Skips channels someone is watching, and admits each sample through the same connection check as Stream Probe: per-profile connection limits, a reservation held until the sample ends, and accounts in a server group deferred. A stream whose account has no free connection is skipped and comes round on a later run. It aborts the sample within one status poll (about 5 s) when a viewer starts on the same account; it narrows, not closes, the race in #1032. Streams that fail to start repeatedly or reconnect too often are marked unstable; see [Channel Defaults](channel-defaults.md#unstable-playback). A stream must have been probed once (Stream Probe) before Playback Probe records anything for it. Only complete samples enter the three-sample window. A failed start, and a sample that dies or ends early after starting, counts toward the start-failure count, so a stream that keeps dying is marked unstable. When a sample ends early, ECM reads the channel status once more: if a viewer started on the same account (the provider may have dropped ECM's connection to make room) or the status cannot be read, the sample counts as stopped for a viewer, not as a failure. Every attempt that reached the provider (including one that hit the deadline, was stopped for a viewer, or was stopped by a task cancel or probe reset) records its time, so failing streams move behind streams not tried yet and wait for the retest interval. A sample stopped with the probe **Cancel** action records nothing. Parameters: **Top Channels** (default 10), **Sample Length (minutes)** (default 5, 4–30: three samples must add up to the 10 minutes needed to classify a stream; a schedule saved with a shorter value earlier runs at 4 minutes), **Retest After (days)** (default 7; a channel's other streams that have a sample or a failed start are retested once their last attempt is older than this) and **Run Budget (minutes)** (default 60; no sample starts unless it fits in what is left, and streams not reached are sampled first on the next run). The run owns the stream prober for its whole duration, so a scheduled Stream Probe, Re-probe or Black Screen Scan that collides is skipped with "already in progress". The probe **Cancel** action stops the running sample at once; **Pause** holds the next stream; a manual probe reset stops the run, and no other probe starts until it has stopped. |
| YAML Backup | Export ECM configuration as YAML to `/config/backups/`. See [Backup & Restore](../backup-restore/index.md). |
| Stats v2 Rollup & Prune | Aggregate the previous day's telemetry into daily rollups, then prune raw rows past the retention window. |
| DBAS Backup | Build a redacted, sealed backup artifact. See [Backup & Restore](../backup-restore/index.md). |
| DBAS Restore | Restore a DBAS backup artifact (dry-run by default). See [Backup & Restore](../backup-restore/index.md). |
| Journal Noise Purge | Purge automated-noise journal entries past the retention window; operator-initiated entries are untouched. |

## Database Cleanup retention

Open **Settings → Scheduled Tasks**, click **Edit** on **Database Cleanup**,
and use **Retention Settings**. Each window is a number of days. Anything
older is deleted the next time the task runs, so lowering a window removes
history you cannot get back.

Three of the windows apply to the whole install rather than to this task
alone, and only an admin can change them:

| Setting | What it keeps | Default |
|-|-|-|
| **M3U snapshot retention (days)** | A copy of a provider's group and stream list, stored each time ECM sees that provider's playlist change. On a large provider each copy can be about 650 KB, so this is often the biggest table in the database. Each provider's newest copy is always kept, whatever its age, because ECM compares the provider's next change against it. Deleting the M3U account in ECM removes all of its copies. For an account deleted in Dispatcharr itself, the task removes its copies too, but only when Dispatcharr returns a complete account list; otherwise it removes none and the result says why. | 30 |
| **M3U change log retention (days)** | The record of groups and streams providers added or removed, shown under **M3U Changes** and used by the change digest. Each entry is small. Deleting the M3U account in ECM removes its entries. For an account deleted in Dispatcharr itself, the task removes them along with its snapshot copies, under the same complete-list rule. | 90 |
| **Client connection history retention (days)** | One entry each time a client starts watching a channel, used for unique viewer statistics. | 90 |

Each accepts 1 to 3650 days. **Save Changes** stays disabled while a value is
out of range or not a whole number.

## Going deeper

- [Maintenance](maintenance.md): the probing, strike, and stale-stream settings several of these tasks act on.
- [Backup & Restore](../backup-restore/index.md): the YAML/DBAS backup and restore tasks in full detail.
- [`docs/api.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/docs/api.md): API reference for reading or triggering scheduled tasks programmatically.
