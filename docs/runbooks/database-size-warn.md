# Runbook: ECM Database File Size

> The on-disk SQLite database (`journal.db`) or its WAL (`journal.db-wal`) has grown past a capacity-planning threshold. Leading indicator of disk pressure: act before the weekly VACUUM stops keeping up.

- **Severity**: P3 warning (size threshold + growth anomaly), P2 page (size > 2 GB)
- **Owner**: SRE
- **Last reviewed**: 2026-05-15
- **Related beads**: `enhancedchannelmanager-ygoqr` (this runbook + metrics + CleanupTask CRON flip), `enhancedchannelmanager-ej995` (WAL checkpoint at startup, in-flight), `enhancedchannelmanager-7i2vv` (Stats v2 retention), `enhancedchannelmanager-dmu8w` (journal-entry retention)

**Alerts that route here:**

- `ECMDatabaseSizeWarn` (warning): body > 500 MB for 30 minutes
- `ECMDatabaseSizePage` (page): body > 2 GB for 10 minutes
- `ECMDatabaseWALSizeWarn` (warning): WAL > 200 MB for 15 minutes
- `ECMDatabaseSizeGrowthAnomaly` (warning): week-over-week delta > 200 MB for 24 hours

**SLO:** Not tied to a numbered SLO. Capacity-planning class: disk-pressure failure modes are operator-environment-dependent and ECM does not make a portable commitment about them.

---

## What this is

`ecm_database_size_bytes` and `ecm_database_wal_size_bytes` are gauges sampled by `observability.update_database_size_metrics` (see `backend/observability.py`). They are emitted at exactly two points:

1. Process startup, after `database._perform_maintenance` purges old journal and bandwidth rows. Startup does not VACUUM (GH #1254).
2. After the weekly `CleanupTask` VACUUM step, whether it completed, failed, or was skipped for lack of free space.

So the value lags the on-disk reality by at most "one weekly cron interval + one container lifetime." For acute investigation, run `du -sh /config/journal.db /config/journal.db-wal` to read the current truth from the filesystem.

The recording rule `ecm:database_size_bytes:weekly_delta` is the week-over-week growth used by `ECMDatabaseSizeGrowthAnomaly`.

## Why this matters

A growing SQLite file is a slow-burn failure mode that the weekly VACUUM normally bounds:

- **Steady state (healthy):** 50-200 MB body, < 50 MB WAL on a long-running install with bd-dmu8w (90-day journal-entry retention) and bd-7i2vv (30-day Stats v2 raw-row retention) applied weekly.
- **Drifted (warn):** > 500 MB body usually means a contributor table has lost its retention boundary OR the operator has the `CleanupTask` set to MANUAL (bd-ygoqr default flipped to CRON for fresh installs, but pre-existing operators keep their persisted choice).
- **Disruptive (page):** > 2 GB body means the weekly VACUUM holds an exclusive lock for seconds-to-minutes, which is operator-visible during streaming. The weekly cleanup may also start failing if the lock duration exceeds the read/write timeout window of concurrent operations.
- **WAL-stalled (warn):** > 200 MB WAL means SQLite's auto-checkpoint is not firing: usually a hung writer holding a transaction open. Distinct from "the working set grew."

## WAL vs body: triage table

The first decision after any of these alerts: is the size in the body, the WAL, or both? They have completely different root causes.

| Body size | WAL size | Most likely cause |
|-|-|-|
| Large | Small | A contributor table is large. Run the table-attribution query below. |
| Small | Large | Checkpointing is stalled. Run the manual checkpoint below. |
| Large | Large | Both: start with the manual checkpoint (cheap), then re-evaluate body size. |
| Healthy | Spiking | Transient writer activity (a Channel Pipeline run, a backup restore). Wait for the next scrape; if it persists, treat as "large WAL." |

## First 10 minutes

1. **Read the current values from the filesystem (ground truth):**
   ```bash
   docker exec ecm-ecm-1 ls -lh /config/journal.db /config/journal.db-wal /config/journal.db-shm 2>&1
   docker exec ecm-ecm-1 df -h /config
   ```
   Compare against the last metric scrape: if there's a wide gap, the metric is stale (no recent VACUUM); the filesystem is what to act on.

2. **Read the gauges (if Prometheus is configured):**
   ```promql
   ecm_database_size_bytes
   ecm_database_wal_size_bytes
   ecm:database_size_bytes:weekly_delta
   ```

3. **Decide WAL-vs-body** using the triage table above.

## Manual WAL checkpoint (WAL-large case)

Cheapest action; safe to run any time. Forces SQLite to flush WAL frames into the body file and truncate the WAL.

```bash
docker exec ecm-ecm-1 sqlite3 /config/journal.db "PRAGMA wal_checkpoint(TRUNCATE);"
```

Expected output is three integers: `(busy, log_pages, checkpointed_pages)`. `busy=0` means the checkpoint completed; `busy=1` means a writer was holding the lock and the checkpoint partially completed. Re-run if `busy=1`.

After the checkpoint, re-read the WAL size:
```bash
docker exec ecm-ecm-1 ls -lh /config/journal.db-wal
```

If the WAL keeps re-growing past 200 MB within an hour, the root cause is a hung writer. See "Hung-writer diagnostic" below.

## Per-table size attribution (body-large case)

SQLite doesn't expose per-table size directly; estimate via `dbstat`:

```bash
docker exec ecm-ecm-1 sqlite3 /config/journal.db <<'SQL'
SELECT name, SUM(pgsize) AS bytes
FROM dbstat
GROUP BY name
ORDER BY bytes DESC
LIMIT 15;
SQL
```

Typical large contributors and the action for each:

| Table | If it's large, ask | Action |
|-|-|-|
| `journal_entries` | Is the cleanup task running? Is `journal_days` config still 90? | Re-enable / shorten retention; trigger manual cleanup task run from Settings → Tasks. |
| `task_executions` | Same as above; default retention is 30d. | Same as above. |
| `session_telemetry` | Is the StatsV2RollupTask running and pruning? Read `ecm_telemetry_raw_rows_pruned`. | Investigate per `stats-v2-row-growth.md`. ADR-007 D1 caps raw rows at 30d. |
| `bandwidth_daily` | This table has 1-year retention, so size > 100 MB is unusual. | Check polling cadence; usually a misconfiguration. |
| `stream_stats` | Probe history. Default retention is 30d. | Trigger manual cleanup task. |
| `m3u_snapshots` | One row per detected provider playlist change, ~650 KB each on a large provider (GH #1254). Default retention is 30d (90d before 0.18.2-0251; installs that saved settings earlier keep the 90 they stored). From 0.18.2-0253 each provider's newest snapshot is kept whatever its age (it is the baseline for the next change), so the floor is one row per provider; deleting the M3U account in ECM removes its rows. From 0.18.2-0273 the cleanup task also removes the rows of accounts deleted directly in Dispatcharr, when Dispatcharr returns a complete account list (the task result names them, or says why it checked none). | Lower **M3U snapshot retention (days)** in the Database Cleanup task's Retention Settings, then run the task. |
| `m3u_change_logs`, `unique_client_connections` | Default retention is 90d each. | Lower **M3U change log retention** / **Client connection history retention** in the same place, then run the task. |

If a non-obvious table dominates, file a bead for retention investigation rather than ad-hoc deleting rows.

## Hung-writer diagnostic (WAL keeps re-growing)

When the manual checkpoint truncates the WAL but it grows back within minutes, a writer is holding a transaction open longer than expected. Common causes:

- A backup-restore task in progress (legitimate; let it complete).
- A misbehaving migration or maintenance script (less common post-bd-zaaey).
- A long-running stats query not committing its read transaction (rare; reads don't block WAL checkpoint, but write transactions do).

Inspect ECM's task status:
```bash
curl -s http://localhost:${ECM_PORT}/api/tasks | jq '.tasks[] | select(.status == "running")'
```

Cross-reference the timestamps of WAL re-growth bursts against task start times in the logs:
```bash
docker logs ecm-ecm-1 --since 1h 2>&1 | grep -E "Starting task|Task completed|Task failed"
```

If nothing in ECM accounts for the held transaction, the writer is likely the SQLite engine itself executing a long migration: check `docker logs ecm-ecm-1 | grep -E "ALEMBIC|migration|VACUUM"` to confirm.

## Cleanup task is MANUAL when it shouldn't be

If `ECMDatabaseSizeGrowthAnomaly` keeps firing despite the operator believing the cleanup runs automatically, verify the schedule via the API:

```bash
curl -s http://localhost:${ECM_PORT}/api/tasks/cleanup | jq '{enabled, effective_enabled, schedules}'
```

Look at `schedules[].schedule_type`: if it's `"manual"`, the operator is on a pre-bd-ygoqr persisted config (the bd-ygoqr CRON default applies only to fresh installs that have no `ScheduledTask` row yet). To enable scheduling without losing the operator's other config:

1. Open Settings → Tasks → Database Cleanup in the UI.
2. Change schedule type from "Manual" to "Cron" with expression `0 2 * * 0` (Sunday 02:00 UTC).
3. Save. The next weekly run will VACUUM and emit the gauge.

The bd-ygoqr CHANGELOG entry for v0.17.0-0039 documents this explicitly so operators can find the rationale.

## VACUUM skipped or failed for lack of free space

In WAL mode a VACUUM writes a compacted copy of the database into the WAL, so it needs about the database's live size free on the `/config` volume (twice that when SQLite's temp directory is on the same volume). The Database Cleanup task checks first. When the room is not there it skips the VACUUM, its result shows `vacuum: skipped: not enough free space`, and the log says:

```
[cleanup] VACUUM skipped: it needs about N MB free on the database volume and M MB is free.
```

The prunes before it still ran, so the freed pages are reused by new writes and the file stops growing. To reclaim the space: lower the retention windows (Settings → Scheduled Tasks → Database Cleanup → **Edit** → Retention Settings: **M3U snapshot retention**, **M3U change log retention**, **Client connection history retention**; stored as `m3u_snapshot_days`, `m3u_change_log_days`, `unique_client_connection_days`), free space on or grow the volume, then run Database Cleanup again.

If a VACUUM fails anyway (`VACUUM failed: database or disk is full`), ECM immediately truncates the WAL it left behind and logs `WAL truncated after the failed VACUUM`. If it logs `WAL could not be truncated` or `WAL not truncated ... (busy)` instead, free space on the volume and restart ECM: startup's TRUNCATE checkpoint releases it. Startup itself never VACUUMs (GH #1254).

## Backup refused or failed for lack of free space

Every backup (the scheduled DBAS backup, **Create backup**, **Save backup**) copies `journal.db` into the system temp directory (`TMPDIR`, else `/tmp`), scrubs the copy and VACUUMs it, so a large database needs room on the temp volume as well as on `/config`. Before writing anything the backup checks each volume it writes to and refuses when one is short (bead `enhancedchannelmanager-nh5gb`). The task result, the HTTP 507 answer and the log say:

```
[BACKUP] Insufficient free disk for the backup: it needs about N MB free on the volume holding /tmp (...) and M MB is free.
```

The temp volume needs the database file's size for the copy, checked before the copy is made. The scrub runs the copy with its journal off, so dropping tables writes nothing beside it (bead `enhancedchannelmanager-5wbii`). After the drops, SQLite's temp directory (`SQLITE_TMPDIR`, else `TMPDIR`, else the first writable of `/var/tmp`, `/usr/tmp`, `/tmp`; with neither variable set, as in the image, `/var/tmp`) needs the pages the copy still holds, for the VACUUM's temporary database; that is checked then, because only then is it known, and a refusal at that point removes the copy too. The kept tables are configuration only, typically a few MB, so the peak is about the file's size: measured on 0.26 to 3.1 GB databases, the temp volume peaked at 1.00 to 1.01 times the file when 1% of its live pages were in kept tables, and at most 1.4 times at 40%. Before build 0.18.2-0255 the copy kept the live database's WAL mode, peaks reached twice the file's size, and the check asked for up to 3 times. The backups directory needs the artifact (the live pages plus logo files), twice that when encrypted. Each volume keeps 64 MiB on top; paths on one volume add up.

To clear it: free space on the named volume, or point `TMPDIR` at a larger volume (Kubernetes: raise the `/tmp` `emptyDir` `sizeLimit`, or mount a volume there). Shrinking the database helps both volumes: lower the retention settings and run Database Cleanup (see the section above). The temporary copy is the whole file, so space a cleanup freed but could not VACUUM away still counts on the temp volume until a VACUUM runs.

If a backup runs out of space mid-write anyway, it removes the partial artifact and the temporary database copy with its `-wal` and `-shm` files, and reports `Insufficient free disk: the backup ran out of space while writing to the volume holding ...`.

**Create backup** and **Save backup** no longer build the ZIP in memory (build 0.18.2-0258, bead `enhancedchannelmanager-ju784`). **Create backup** writes it to `ecm-backup-download-XXXXXXXX.zip` in the temp directory and streams it from there; **Save backup** writes it straight into `/config/backups`, as `ecm-backup-<date>_<time>.zip.partial` until it is complete, then gives it its final name, so a save that is killed partway never leaves a truncated backup in the list. So the temp volume needs room for the ZIP as well as the database copy on **Create backup**, and `/config/backups` needs room for the ZIP on **Save backup**. The ZIP is checked as the sum of the files it archives (`settings.json`, `journal.db`, `uploads/logos/`) plus a small allowance; the message names it as "temporary backup ZIP" or "the saved backup file".

A backup or restore that was killed outright (SIGKILL, the OOM killer, a lost container) cannot clean up after itself. Since build 0.18.2-0258 ECM removes what it left at startup (bead `enhancedchannelmanager-4khr9`): `ecm-backup-journal-*.db` copies with their `-wal`, `-shm` and `-journal` files, `ecm-backup-download-*.zip` and `ecm-legacy-restore-*` directories, in both the system temp directory and SQLite's temp directory; decrypted restore copies (`ecm-restore-dec-*.zip`, which can hold credentials in the clear) and, since bead `enhancedchannelmanager-uzoii`, restore upload copies (`ecm-restore-up-*.zip`, up to 2 GiB each) in `/config/dbas/restore_uploads/` and its `ecm-saved-restore-*` directories, with no age limit; and unfinished **Save backup** and DBAS backup files (`ecm-backup-*.zip.partial`, and `ecm-backup-*.zip.enc.partial` for an encrypted DBAS backup, bead `enhancedchannelmanager-nk7se`) in `/config/backups`. It removes only files with those exact names, owned by the ECM user, never through a symlink, and never one a running backup still holds (each backup keeps a lock on its files; the HTTPS subprocess runs the same startup while the main process may be mid-backup). It logs `[BACKUP] Removed N stale backup temp file(s) (X MB) from /tmp, left by a backup or restore that did not finish`. If the log instead says `Kept N backup temp file(s) ... that a running backup or restore still holds` and no backup is running, or the temp filesystem does not support `flock` (the sweep then keeps everything, and since bead `enhancedchannelmanager-n8c5i` so does the six-hour sweep of `/config/dbas/restore_uploads/`), remove them by hand while no backup or restore is running: `ls -la /tmp/ecm-backup-* /var/tmp/ecm-backup-* /tmp/ecm-legacy-restore-* /config/dbas/restore_uploads/ /config/backups/*.partial`.

## After resolution

- Update `ecm:database_size_bytes:weekly_delta` after the next weekly cleanup completes: the alert auto-clears once the delta drops below 200 MB.
- If the resolution involved retention-tightening on a contributor table, file a bead noting the new retention target and a follow-up to revisit after 30 days of data.
- If the resolution involved manual SQL deletion of rows, file an incident postmortem: that's a recovery action that should never be ad-hoc.

## Related runbooks

- [`stats-v2-row-growth.md`](./stats-v2-row-growth.md): companion alert when the `session_telemetry` table specifically is the contributor.
- [`readiness_availability.md`](./readiness_availability.md): when DB size is large enough that readiness probes start timing out, cascade into SLO-1.
