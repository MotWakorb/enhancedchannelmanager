# Runbook: Disaster Recovery (ECM Configuration Restore)

> Restore ECM + Dispatcharr configuration from a DBAS backup artifact after host failure, data loss, or a corrupt Dispatcharr instance.

- **Severity**: P1 (complete configuration loss) / P2 (partial data loss, instance degraded)
- **Owner**: SRE / Operator
- **Last exercised**: 2026-08-18 against a live ECM (`ecm-ecm-1`, build
  `0.18.1-0116`) and Dispatcharr 0.28.2. What was actually run: Diagnosis
  Steps 1, 3 and 5, and the log/database inspection block in Phase 1.1. Steps 2
  and 4 read a backup artifact and that instance had none, so their commands are
  unexercised against a real file. Every command that writes, deletes, or
  authenticates against another system carries a `NOT EXECUTED` marker inline
  (`grep -n 'NOT EXECUTED'` finds all of them); none of those was run.
- **Related beads**: `enhancedchannelmanager-0i2vt` (epic), `enhancedchannelmanager-sxx9x` (this doc)
- **Related ADR**: ADR-012 (`docs/adr/ADR-012-dbas-absorption-approach.md`)

---

## Alert / Trigger

- **Manual trigger**: Host failure, container loss, or accidental bulk-deletion that destroyed Dispatcharr configuration.
- **Manual trigger**: Post-migration: need to restore an archived configuration onto a freshly installed Dispatcharr.
- **Alert**: If `ECMSyncStalledTargetDrift` fires and the standby instance needs to be promoted, use this runbook to restore the latest backup onto the standby before treating it as primary.

---

## Symptoms

- Dispatcharr has no channels, M3U accounts, or EPG sources (fresh/wiped instance).
- ECM has lost its `journal.db`, settings, or logo files.
- The `/api/health/ready` endpoint returns unhealthy due to missing Dispatcharr configuration.
- Channels were bulk-deleted accidentally and the instance needs to be rolled back.

---

## Diagnosis

!!! note "Where these commands run"
    `/config` is **inside the ECM container**, on the `ecm-config` volume that
    `docker-compose.yml` declares. A default deployment gives it no host path at
    all, so every `/config/...` command below is prefixed with `docker exec`.
    Running one bare on the Docker host answers `No such file or directory`,
    which mid-incident reads like the backups are gone.

    `docker exec` starts your command directly: there is no shell in the
    container to expand a wildcard. A bare `docker exec … ls /config/backups/*.zip`
    is expanded by the shell **on the host**, where `/config` does not exist, so
    it fails or is passed through literally and `ls` reports the pattern as
    missing. That is the same false "the backups are gone" signal, one layer
    down. Any `/config` command with a `*` in it therefore runs inside an
    explicit `sh -c '…'`.

### Step 1: Confirm you have a usable backup

```bash
docker exec ecm-ecm-1 sh -c 'ls -lh /config/backups/ecm-backup-*.zip'
```

Expected: one or more `.zip` files sorted by timestamp. The most recent is the best candidate.

If no local backup exists, check your configured cloud destinations (S3 bucket, WebDAV server, GDrive folder) for the most recent artifact.

### Step 2: Verify the artifact integrity

Only backups made by the DBAS backup task (`dbas_backup`, the scheduled or manual
task run) have a checksum file. It is `<artifact>.sha256` next to the ZIP. A backup
saved with `POST /api/backup/save` writes the ZIP alone, so it has no `.sha256`.
List what is there first:

```bash
docker exec ecm-ecm-1 sh -c 'ls -l /config/backups/ecm-backup-*'
```

**If the ZIP has a `.sha256` file**, check it:

```bash
docker exec -w /config/backups ecm-ecm-1 \
  sha256sum -c ecm-backup-YYYY-MM-DD_HHMMSS.zip.sha256
```

Expected output: `ecm-backup-YYYY-MM-DD_HHMMSS.zip: OK`

If the hash does not match, the artifact is corrupted. Use an earlier backup.

**If the ZIP has no `.sha256` file**, that is not corruption: it is a backup that was
never given one. Do not discard it for that reason. There is no stored hash to compare
against, so you cannot prove it is unchanged since it was written. Instead:

- Record its hash now, so a later copy can be compared against it:
  `docker exec -w /config/backups ecm-ecm-1 sha256sum ecm-backup-YYYY-MM-DD_HHMMSS.zip`
- Test the archive:
  `docker exec -w /config/backups ecm-ecm-1 python3 -m zipfile -t ecm-backup-YYYY-MM-DD_HHMMSS.zip`
  The command exits 0 whether or not it found a problem, so read the output, not the
  exit code. A sound archive prints only `Done testing`. An archive with a damaged member
  prints a line starting `The following enclosed file is corrupted:` and then still prints
  `Done testing`. A truncated or non-ZIP file instead stops with a `BadZipFile` error.
- Use the DBAS restore's own checks in Phase 2 and Phase 3. The restore task validates the
  artifact's manifest, schema version and member integrity before it decodes or writes
  anything, and **Run preview** (the default) is a dry run that writes nothing. This is a check at
  restore time, not a substitute for a stored hash.

### Step 3: Check ECM is running and can reach Dispatcharr

```bash
docker exec ecm-ecm-1 python3 -c "
import json, os, urllib.error, urllib.request
port = os.environ.get('ECM_PORT', '6100')
try:
    response = urllib.request.urlopen(f'http://localhost:{port}/api/health/ready', timeout=5)
except urllib.error.HTTPError as error:
    response = error   # a degraded readiness answer is a 503 carrying the same body
print(response.status)
print(json.dumps(json.load(response), indent=2))
"
```

!!! note "Why `python3`, and why the `HTTPError` branch"
    The ECM image ships no `curl` and no `wget`. The command most operators
    reach for first,
    `docker exec ecm-ecm-1 curl -s http://localhost:6100/api/health/ready`,
    fails with `executable file not found`, which during an incident reads like
    a dead container. `python3` is always present (it is what runs ECM). The
    backend listens on `ECM_PORT`, default `6100`. It has never served on
    `8080`.

    `urlopen` raises `HTTPError` on any non-2xx status, and `/api/health/ready`
    answers **503** whenever a subcheck is degraded. That is the state named in
    Symptoms above, and the reason you are running this step. Without the `except`
    branch the command exits 1 with a traceback and prints no body at all, so the
    `"dispatcharr"` field this step asks you to read never appears. `HTTPError`
    is file-like, so reading the body off it needs nothing else.

Expected: `"status": "ready"` with `"dispatcharr": {"status": "ok", …}`. This one
call is also the Dispatcharr reachability check: ECM probes its **configured**
Dispatcharr URL, so a green result here proves the exact path the restore
pipeline uses. If Dispatcharr is unreachable, resolve that first: the restore
writes directly to the Dispatcharr API.

`/api/health/ready` is public, so this needs no credentials.

### Step 4: Determine if the artifact is encrypted

```bash
docker exec ecm-ecm-1 python3 -c "
with open('/config/backups/ecm-backup-YYYY-MM-DD_HHMMSS.zip','rb') as f:
    print('ENCRYPTED' if f.read(8)==b'ECMBKENC' else 'PLAINTEXT')
"
```

If `ENCRYPTED`: have the passphrase ready before proceeding. If the passphrase is lost, you cannot decrypt this artifact. Go to an older unencrypted backup.

Note that encrypted does not imply credential-bearing. Only an artifact taken with **Include credentials** preserves the recognized structured provider credential fields, credential-bearing URL values, and ECM accounts; an encrypted artifact taken without it applies the same structured redaction rules as a standard one, and nothing in the file distinguishes the two. If you are recovering onto a fresh instance and need those credentials to travel, confirm which artifact you have before planning around it.

### Step 5: Confirm the restoring build is not older than the artifact

```bash
docker exec ecm-ecm-1 python -c "import os,urllib.request,json; \
print(json.load(urllib.request.urlopen('http://localhost:%s/api/health' % os.environ.get('ECM_PORT','6100'))))"
```

Compare that version against the `app_version` in the artifact's `manifest.json`. The restore screens do not display it, so for a plain artifact read it from the ZIP, or from your records of which build took the backup. **Restore only with the build that produced the artifact or a newer one.**

`schema_version` did not move when full redaction shipped, so the version gate will **not** stop you from restoring a new artifact with an older ECM. That combination has three known problems, all of which arrive behind an apparently successful restore:

1. **The restoring admin can be signed out of their own instance.** Older ECM has no step that preserves the destination's accounts across a restore, and a standard credential-redacted artifact carries none of its own accounts. During a DR rebuild this looks like the restore working and then dropping you at the setup wizard on an instance you were administering.
2. Alert-method `username` and `chat_id` are written in as the literal text `***REDACTED***`.
3. An alert method whose configuration could not be read at backup time is left as the literal text `***REDACTED***` in its entirety and stops sending notifications until reconfigured.

None is retroactively fixable. If you are rolling ECM back, roll back to an artifact taken before the upgrade instead of restoring a newer one onto the older build.

---

## Resolution

### Phase 1: Pre-restore (5 minutes)

**1.1 Take a fresh backup of current state (if any state exists).**

If the Dispatcharr instance still has any configuration (even partial), snapshot it first:

Use the UI: **Settings → Backup & Restore → Configuration Backup → Create
Configuration Backup**. This runs the DBAS backup task, and the new `.zip`
appears in **Saved Backups** when it finishes. Or, from the Docker host, run the
same task through ECM's published port (`ECM_PORT`, default `6100`):

```bash
# NOT EXECUTED during the last exercise: this writes a new artifact.
# Runs the DBAS backup task (dbas_backup), the same task the button runs.
# YOUR_TOKEN is an ECM administrator's session token — a signed-in human.
# The MCP API key is refused here (403).
curl -s -X POST http://localhost:6100/api/tasks/dbas_backup/run \
  -H "Authorization: Bearer YOUR_TOKEN"
```

Do not use `POST /api/backup/save` for this. It writes the full-backup ZIP,
not a DBAS artifact, and the DBAS restore below is the wrong tool for it.

!!! danger "If this backup fails with a scrub error, that is the control working"
    ECM removes its accounts, credentials, telemetry and history from the artifact's copy of
    `journal.db` before writing anything. If it cannot open, read or rewrite that database, the
    **whole backup fails and no artifact is written**. Earlier builds fell back to shipping the
    database untouched behind a success, which is the outcome this replaces. Do not work around
    it, and do not treat it as backup-system corruption.

    In a DR context the cause is usually the incident itself: a truncated or damaged
    `/config/journal.db`, a full or read-only `/config` volume, or an interrupted earlier restore.

    ```bash
    docker logs --since 30m ecm-ecm-1 2>&1 | grep BACKUP
    docker exec ecm-ecm-1 sh -c 'ls -l /config/journal.db && df -h /config'
    docker exec ecm-ecm-1 python -c "import sqlite3; print(sqlite3.connect('/config/journal.db').execute('PRAGMA integrity_check').fetchall())"
    ```

    The last command prints the check result. `[('ok',)]` means the database is sound. Any
    other output (a list of problems, or a `DatabaseError` such as `file is not a database`)
    means it is damaged. The image has no `sqlite3` command-line tool, which is why this runs
    through Python.

    If the database is damaged, skip the pre-restore snapshot and proceed. You are about to
    replace that state anyway, and a failed snapshot must not stall the recovery. Record that you
    have no pre-restore backup before you continue.

**1.2 Choose how to open the restore.**

Go to **Settings → Backup & Restore**. There are two entry points, and both run the same restore task with the same checks:

- **The artifact is in Saved Backups** (the usual case when ECM's own `/config/backups/` survived). Find the `.zip` in the **Saved Backups** list and click its **Restore as DBAS backup** action (the restore icon; the tooltip reads "Restore as DBAS backup (v0.18.0+ format, dry-run first)"). The **Restore Saved DBAS Backup** dialog opens against that file, with no download or upload. Do not click the neighbouring **Restore as legacy full backup** action: that restores a Full Backup `.zip` (the format **Download Full Backup** writes), not a DBAS artifact.
- **The artifact is a file you hold elsewhere** (an off-host copy or a cloud download). In the **Restore DBAS Backup** card, click **Restore from artifact...**. The **Restore DBAS Backup** dialog opens.

### Phase 2: Select and validate (2 minutes)

**2.1** Provide the artifact.

- From **Restore from artifact...**: drag and drop the `.zip` onto the dialog, or click it to browse. If the file is encrypted, ECM detects that on its own, marks it "Encrypted artifact — passphrase required", and shows a **Passphrase** field. Enter the passphrase used when the backup was created.
- From **Restore as DBAS backup**: the file is already chosen. If it is encrypted, tick **This backup is encrypted** and enter the **Passphrase**.

The restore task validates the artifact when you run the preview in Phase 3, before anything is decoded or written:

- Decompression-bomb check (header scan only, nothing decompressed).
- `manifest.json` presence and integrity.
- `schema_version` compatibility (artifact must not be newer than this ECM build).
- Per-member SHA-256 verification.

If validation fails, stop and use an older backup. A failure is shown as an error in the dialog, or as a "Preview not run: pre-flight refused this backup" banner that lists the reasons. Nothing is changed in either case. ECM does not display the artifact's `schema_version` or `app_version`; see Diagnosis Step 5 for the version check.

**2.2** Answer **Channels that already exist here**. This question appears in both dialogs, and it only matters for channels in the backup that already exist on this instance. It does not affect channels the restore creates. Choose one:

- **Keep their current guide data, logos, and grouping** (the default, and recommended).
- **Replace their guide data, logos, and grouping with the backup's.** Any guide link or logo set on those channels by hand is lost, channels move into the groups the backup puts them in, and undo cannot bring it back.

On a rebuild onto an empty instance every channel is created, so the two options do the same thing. Leave the default. The preview in Phase 3 reports what the restore would do to channels that already exist before you commit.

### Phase 3: Dry-run preview (3 minutes)

**3.1** Run the preview. It is a dry run and writes nothing.

- In **Restore Saved DBAS Backup**, click **Run preview**. This dialog only offers a preview first.
- In **Restore DBAS Backup**, leave **Preview (dry run)** selected (the default; the other choice is **Apply**) and click **Run preview**.

The dialog shows "Stage N of 13" with the current stage name while it runs. The thirteen stages are: Pre-flight validation, M3U accounts, EPG sources, Channel groups, Channel profiles, Stream profiles, User agents, Users, Channels, Streams, Logos, Applying deferred settings, Finalizing.

**3.2** Review the per-category counts. Each category shows **Will create**, **Will update**, **Will skip** and **Failed**. The restore carries every category the artifact contains: the dialog has no way to select or deselect categories. The report can list up to 16 categories: M3U accounts, EPG sources, Channel groups, Channel profiles, Stream profiles, Channels, Streams, User agents, Server groups, DVR rules, Upcoming recordings, Dispatcharr settings, ECM settings, Alert methods, Users, Logos. Only categories present in the artifact appear.

| Category | Expected count | What to check |
|-|-|-|
| M3U accounts | Matches source instance | Wrong count = wrong backup |
| Channel groups | Matches source instance | |
| Channels | Matches source instance | |
| Logos | Any non-zero count | As of `0.18.1-0024`, logos uploaded through ECM's own Logo Manager have their image bytes archived in the backup and restore intact, and a logo failure is a non-fatal restore category: it is counted and named in the report instead of aborting the whole restore. Logos referenced by a remote http(s) URL are unaffected either way and always round-tripped from their URL. **On builds before `0.18.1-0024`,** a logo uploaded through ECM's own Logo Manager was never archived, and the resulting miss aborted and rolled back the entire restore. On builds before `0.18.1-0032`, the preview also can't be trusted for this category specifically: it may report logo failures that don't occur on apply, or miss the one that will (`enhancedchannelmanager-dgnms`). |
| Users | Matches the Dispatcharr accounts in the source instance, if the artifact carries any | Restored accounts are made unusable on purpose; see 6.4a. |

**3.3** If counts look wrong: verify you opened the correct artifact. Do not apply if the category counts are significantly lower than expected.

**3.4** Read the preview for these signals before you apply.

- **Credential re-entry alert.** If the backup was taken without credentials (the default), an alert reads "N accounts will need credentials re-entered after this restore" and lists each account with the fields to re-enter. Expect this on any standard artifact. It is your to-do list for Phase 6.
- **Skip reasons.** Expand a category's **Will skip reasons** to see why items are skipped. The labels include "Already exists (identical)", "Already exists (matched by name)", "Excluded by operator", "Current admin preserved", "Unsupported in this version", "Dependency unresolved" and "Scheduled time has passed". A skip is not a failure; "Dependency unresolved" is the one to read, because something the item needs is missing.
- **Failed reasons.** Expand **Failed reasons** on any category with a non-zero Failed count. The labels include "Validation error", "Dependency unresolved", "Upstream API error", "Upstream timeout" and "Conflict". Resolve these before you apply.
- **Channels that cannot play.** On a standard artifact the preview names the channels that will have no playable stream until a provider refresh (see 6.3).
- **Pre-flight refusal or unreadable destination.** "Preview not run: pre-flight refused this backup" or "Preview incomplete: the destination could not be read safely" means nothing was checked and **Apply these changes** is withheld. Fix the cause (usually Dispatcharr connectivity, Diagnosis Step 3), then use **Back to options** and run the preview again.

### Phase 4: Apply (15–30 minutes depending on logo count)

**4.1** Click **Apply these changes** on the preview result. (In **Restore DBAS Backup** you can instead pick **Apply** before running and click **Apply restore…**, but run the preview first.) To change the Keep/Replace choice, click **Back to options** first and run the preview again.

**4.2** An **Apply DBAS Restore** confirmation opens: "This overwrites current ECM/Dispatcharr configuration with the contents of" the file name, and "This cannot be undone." Type the backup's exact file name, then click **Apply restore**.

**4.3** Monitor live progress. The dialog shows "Stage N of 13" with a per-stage item count and a percentage. Do not navigate away while it runs. The stages run in this fixed order:

1. Pre-flight validation
2. M3U accounts
3. EPG sources
4. Channel groups
5. Channel profiles
6. Stream profiles
7. User agents
8. Users
9. Channels
10. Streams
11. Logos
12. Applying deferred settings
13. Finalizing

**4.4** Wait for the "Restore complete" banner and the per-category report.

### Phase 5: Interpret the result

| Outcome (banner) | Action |
|-|-|
| **Restore complete** | Go to Phase 6: verification. |
| **Restore complete — some items could not be restored** | Everything else was restored and nothing was rolled back. Expand each category's **Failed reasons**, decide whether the missing items matter, then go to Phase 6. |
| **Restore failed — your configuration was rolled back** | The rollback ran cleanly. Instance is at pre-restore state. Diagnose the failure in the category's **Failed reasons** and retry. See Phase 5a. |
| **Restore failed — state could NOT be fully rolled back** | **Critical: stop.** See Phase 5b. |

**Phase 5a: Rolled-back failure:**

Expand **Failed reasons** on the failed categories and read the label and item name. Common causes:
- Dispatcharr returned an API error for a specific entity. Check Dispatcharr logs: `docker logs dispatcharr 2>&1 | tail -100`.
- Network timeout. Confirm ECM-to-Dispatcharr connectivity by re-running the
  Step 3 readiness command and reading its `"dispatcharr"` check. Expect a
  **503** here rather than a 200: that is the degraded answer, and the Step 3
  command prints its body. Do not probe a hardcoded `dispatcharr:8080`. That
  host and port are wrong on every deployment this runbook has been exercised
  against, and the name does not resolve at all when ECM runs with
  `network_mode: host`. ECM's own probe uses the Dispatcharr URL configured in
  **Settings → Dispatcharr Connection**, which is the URL the restore actually
  writes to.
- Name conflict on the destination. If the destination has existing entities with conflicting names, the restore skips or fails them. Consider wiping the destination first if this is a fresh install.

After resolving the cause, re-attempt from Phase 3. If the failure is "Dependency unresolved" on Dispatcharr settings, the backup carries a settings key this Dispatcharr version does not have, and retrying against the same destination fails the same way. Restore against a Dispatcharr version that has that key, or use an older backup.

**Phase 5b: Rollback incomplete (instance in partial state):**

The restore created some entities and could not roll them back. The report's **Manual cleanup required** panel lists them.

Get the residue list from that panel, then delete
each listed entity via the Dispatcharr UI or API.

**First, mint a Dispatcharr token.** `DISPATCHARR_TOKEN` is not something ECM
shows you: ECM obtains one for itself by posting its stored Dispatcharr
credentials to `/api/accounts/token/` (`backend/dispatcharr_client.py`) and never
surfaces the result. Do the same by hand with the same operator credentials you
set in **Settings → Dispatcharr Connection**:

```bash
# NOT EXECUTED during the last exercise: this authenticates to Dispatcharr.
# DISPATCHARR_URL is the value from ECM Settings → Dispatcharr Connection
# (for example http://192.0.2.20:9191) — Dispatcharr's default port is 9191.
export DISPATCHARR_URL=http://192.0.2.20:9191
read -r -p 'Dispatcharr username: ' DISPATCHARR_USER
read -rs -p 'Dispatcharr password: ' DISPATCHARR_PASS; echo
export DISPATCHARR_USER DISPATCHARR_PASS

# Build the JSON body with python3 and stream it to curl as a config file on
# stdin, so the password is never a command-line argument.
DISPATCHARR_TOKEN=$(python3 <<'PY' | curl --config - -sS -X POST \
  "$DISPATCHARR_URL/api/accounts/token/" -H 'Content-Type: application/json' \
  | python3 -c '
import json, sys
raw = sys.stdin.read()
try:
    print(json.loads(raw)["access"])
except Exception:
    print(f"login failed; Dispatcharr answered: {raw[:200]!r}", file=sys.stderr)
'
import json, os
body = json.dumps({"username": os.environ["DISPATCHARR_USER"],
                   "password": os.environ["DISPATCHARR_PASS"]})
print('data = "%s"' % body.replace("\\", "\\\\").replace('"', '\\"'))
PY
)

# The password is no longer needed. Do not leave it in the environment.
unset DISPATCHARR_PASS
```

!!! warning "Why the password goes through stdin and not `-d`"
    `read -rs` keeps the password off the terminal and out of shell history, but
    that is only half of it. A password interpolated into `curl -d "{…}"` lands
    in the process's argument list, which on Linux is **world-readable** at
    `/proc/<pid>/cmdline` for as long as the request runs, so any other local
    account can read it. `curl --config -` takes the same body off stdin
    instead, which nothing outside the process can see. This is the shape
    `docs/runbooks/mcp-release-verification.md` already uses for the MCP key.

    `python3` builds the JSON rather than the shell, because a password
    containing `"` or `\` (both are legal) produces malformed JSON when pasted
    into a shell-quoted literal. Dispatcharr answers that with a `400`, and the
    old one-line extractor met it with a Python traceback rather than the empty
    token this runbook tells you to expect.

    `export` puts the credential in the environment, which is readable only by
    your own account (`/proc/<pid>/environ` is mode 0400), not by every local
    user. `unset DISPATCHARR_PASS` as soon as the token is minted. The token
    itself is a bearer credential too: `unset DISPATCHARR_TOKEN` when you are
    finished, or close the shell.

An empty `DISPATCHARR_TOKEN` means the login failed. Fix that before deleting
anything, or every delete below will 401 while looking like it worked.

**Then delete each residue entity**, checking the status code:

```bash
# NOT EXECUTED during the last exercise: this deletes Dispatcharr entities.
# Example: delete a channel group by its destination ID.
# `printf` is a shell builtin, so the token is not a separate process's argv
# either; curl reads the header off stdin exactly as it read the body above.
ID=123
printf 'header = "Authorization: Bearer %s"\n' "$DISPATCHARR_TOKEN" | \
  curl --config - -sS -o /dev/null -w 'DELETE -> %{http_code}\n' \
    -X DELETE "$DISPATCHARR_URL/api/channels/groups/$ID/"

# Confirm absence: re-GET the id. 404 means it is gone.
printf 'header = "Authorization: Bearer %s"\n' "$DISPATCHARR_TOKEN" | \
  curl --config - -sS -o /dev/null -w 'GET -> %{http_code}\n' \
    "$DISPATCHARR_URL/api/channels/groups/$ID/"
```

!!! warning "Check the status code and the re-GET, not the content type"
    Dispatcharr serves its web UI from the same origin, so a **mistyped API path
    does not answer with a clean `404`**, and it deletes nothing. What it answers
    depends on the method: a `GET` on an unknown `/api` path returns `200` with an
    HTML page, and a `DELETE` on `/api/channel-groups/` was seen to return `403`
    with an HTML body (a 2026-12 throwaway-stack exercise). Either way the HTML is
    not Dispatcharr's JSON API talking. The channel-group route is
    `/api/channels/groups/`, which is what ECM itself calls.

    A content-type check does not separate success from failure here. Dispatcharr
    is a Django REST Framework app: a wrong ID (404) and an expired or wrong token
    (401/403) both answer `application/json` while deleting nothing, and a
    *successful* `DELETE` answers **204 with no body and no content type at all**.
    So read `%{http_code}`: `204` (or `200`) is the delete, `401`/`403` is your
    token (a `403` with an HTML body is the mistyped path, not a permissions answer), `404` is the wrong ID or the wrong path, and anything `text/html`-ish
    is the web UI answering, not the API.

    The re-`GET` is the part that actually proves absence. `404` on the re-`GET`
    is the only evidence the entity is gone.

Repeat for each listed entity type and ID. Once all residue is deleted, take a fresh local backup and retry the restore from Phase 3.

### Phase 6: Verification (5 minutes)

**6.1** Navigate to **Channels** in ECM and confirm the channel count matches the backup.

**6.2** Check channel groups are present: **Settings → Channel Groups**.

**6.3** Run an M3U refresh. This confirms streams are populating **and**,
as of `0.18.1-0033`, repairs the channel bindings: a completed refresh
reattaches any channel still holding a placeholder stream onto the real
provider stream, then removes the leftover placeholders and the synthetic
`ECM Custom Streams (DBAS restore)` account. On a restore from a standard
(redacted) artifact, this is the step that makes the lineup playable, and
it is why you re-enter the provider credential before running it.

```bash
# NOT EXECUTED during the last exercise: this starts a real M3U refresh.
# YOUR_TOKEN is an ECM administrator's session token.
curl -s -X POST http://localhost:6100/api/tasks/m3u_refresh/run \
  -H "Authorization: Bearer YOUR_TOKEN"
```

The scheduled `m3u_refresh` task above and the Refresh action on an
individual account both trigger the reattach. A "refresh all accounts"
call (`POST /api/m3u/refresh`) and a refresh performed in Dispatcharr's
own UI do not; those are picked up on the next scheduled `m3u_refresh`
run. On builds before `0.18.1-0033` no refresh reattached anything, and
recovery required re-running the whole restore after the refresh.

**6.4** Run an EPG refresh if guide data is absent.

**6.4a Restored Dispatcharr accounts are deliberately unusable.** Every
Dispatcharr account the restore created (the Users category is always carried
when the artifact has one):

- has a **fresh random password that ECM generates and discards**. No password
  or hash ever crosses from the archive: Dispatcharr's API never exposes one.
  Nobody can sign in to a restored account until you set its password out of
  band.
- is forced **non-privileged**: `is_superuser` and `is_staff` are set false and
  `user_level` to 0, whatever the archive claimed. Re-grant only the privileges
  each account actually needs, deliberately.
- is **skipped, never overwritten**, when its username already exists on the
  destination. The account you are signed in as is likewise never overwritten,
  deleted, disabled, or demoted. It is identified by the credential you
  authenticated with, not by a name in the archive.

Expand the Users category's skip reasons ("Already exists (identical)", "Current admin preserved") before assuming an account was restored.
This policy is enforced in `backend/dbas/importers/users.py` and pinned by
`backend/tests/dbas/test_users_importer.py`.

**6.4b TLS certificates are not part of a DBAS restore.** The DBAS artifact
carries Dispatcharr entities and ECM settings; ECM's `tls/` directory is not one
of its categories, so a DBAS restore never reinstates a certificate or private
key. After host loss, reinstall or reissue the ECM certificate yourself
(**Settings → TLS**) and expect HTTPS to be down until you do.

A **legacy full ZIP** is different: it can contain `tls/`, including the private
key, and a legacy restore does write that directory back. Treat every backup
artifact as a secret regardless of format: store it with the same care as the
key itself.

**6.4c** If you restored a **legacy full ZIP** (not the DBAS artifact), read the
notices on the restore response before anything else. A standard artifact carries no ECM
accounts, so a rebuilt instance lands at first-run setup and the notice says so; create the
admin account and sign in. A second notice names any configured surface this instance had
before the restore and does not have after, which for a standard artifact means cloud storage
targets, sync targets, M3U digest settings, or event-sync exclusions. Those are read from the
live instance on both sides of the restore, so the notice names only what you actually lost.
Re-establish each one and record it in the incident. The DBAS artifact restore does not write
`journal.db` and emits no notices.

**6.5** Test playback on one channel per M3U provider to confirm stream assignment worked.

**6.6** If logos are missing (red banner on restore-complete), and the restore still reached this phase, it's a warning: channels work. Re-upload logos manually or re-run an EPG logo match. On builds before `0.18.1-0024`, a restore that never completed and instead reported `partial_failed_rolled_back` at the logo category was the fatal case: the whole restore rolled back, not just the logos. As of `0.18.1-0024` a logo failure cannot cause that outcome.

---

## Escalation

If the restore repeatedly fails or if the rollback-incomplete state cannot be resolved within 30 minutes:

1. Preserve the restore-complete report (screenshot or copy the text).
2. Note the restore ID from the ledger filename: `ls /config/dbas/restore_ledger_*.json`.
3. File an incident bead with: artifact name, schema_version, the failed reasons, and the entity residue list.

---

## Post-incident

- [ ] Take a fresh backup from the recovered instance once verification passes.
- [ ] If you used an old backup, file a bead to investigate why newer backups were not available.
- [ ] If the restore pipeline itself failed (not a data issue), attach logs and file a bead.
- [ ] Update cloud destination configuration if the incident exposed a gap in off-host storage coverage.
- [ ] Consider enabling [Cross-Instance Sync](../user_guide/backup-restore/cross-instance-sync.md) for a standing DR standby.
- [ ] Schedule a postmortem if this was P1 (use `/postmortem` skill).

---

## Recurring maintenance

> Added 2026-08-03 (bead `enhancedchannelmanager-nvhg7`). `COMPONENTS.md` tags `dbas-backup` as the highest-care home-lab component: "restore must stay periodically exercised." Before this section, nothing prompted or enforced that — the only round-trip exercise this restore pipeline had ever received was a manual one-off doc-test run. **Tier: home-lab.** This is a documentation-level operational habit, not enforced infrastructure — there is no scheduled task or CI gate behind it (see "Future automation path" below).

**Do this monthly**, or immediately after any change to the backup/restore pipeline itself:

1. Go to **Settings → Backup & Restore → Saved Backups** and locate the most recent artifact (the one your regular schedule actually produced — don't manufacture a fresh one for this check; the point is to exercise what you would actually reach for in an incident).
2. Click that artifact's **Restore as DBAS backup** action (the restore icon on its row) — this opens the restore modal directly against the saved file, no download/upload round-trip required, and defaults to a counts-only dry run. Click **Run preview**. This is a dry-run — nothing is written. See [Verify a backup](../user_guide/backup-restore/verify-a-backup.md) for what a restore validates before the preview runs (decompression-bomb guard, manifest integrity, schema-version gate, per-member SHA-256) — that guide covers both this saved-backup path and the upload-a-file variant for artifacts from elsewhere, and the same checks and dry-run-first contract apply to both.
3. **What to check in the report:**
   - Every category you expect present (M3U accounts, channel groups, channels, EPG sources, settings, etc.) has a row, and its counts are in the neighborhood you expect for your instance — not zero, not wildly off.
   - **FAILED is 0**, or every non-zero FAILED row has a reason you already understand (see the `DEPENDENCY_UNRESOLVED` case in the next bullet — a settings key the destination doesn't have). A settings key skipped for being denylisted (credential/auth/instance-identity — see `backend/dbas/importers/settings_agents.py`) is reported as a separate **skipped** count, never as FAILED — it can never be the explanation for a non-zero FAILED row.
   - As of build 0015 (bead `y6zg6`), the dry-run **resolves settings keys against the destination** and reports `DEPENDENCY_UNRESOLVED` for any key that would 404 on apply — the same check and the same message the apply path uses. A clean preview on the Settings category is a real signal that those keys would apply; it is not a claim your Dispatcharr credentials or connectivity are also fine (see "What the preview does not check" in the Verify-a-Backup guide) — the preview cannot predict every class of upstream error.
   - No unexpected warning banner on the artifact itself. As of build 0019 (bead `zt3kf`), a backup that failed to gather one or more categories from Dispatcharr at capture time reports **warning-level, with the affected categories named** — it no longer masquerades as a clean SUCCESS. If your monthly artifact carries this warning, the backup you'd be restoring from is degraded; treat that as the finding, not the dry-run.
4. **Do not click Apply** as part of this exercise. A monthly maintenance check is a preview only, against a real artifact, on your real instance. If you do want to prove the apply path end to end, do it against a disposable or throwaway Dispatcharr instance, never the production one: see `tests/dbas-test-env/` for the project's own disposable-instance tooling.
5. **On any failure or surprise** (unexpected FAILED rows, a degraded-backup warning, counts that don't match expectations): file a bead capturing the artifact name/date, the report's counts and failure details, and whether this is the first month it's happened. Do not silently re-run and move on — a monthly check that "resolves itself" on retry without an explanation is exactly the kind of drift this section exists to catch.

### Future automation path

If this project ever moves up-tier from home-lab, a periodic restore exercise could be wired into CI rather than remaining a manual monthly habit: bead `1zwmr` (referenced from `backend/dbas/stream_matcher.py` and its tests) already flags stream-matching behavior that needs a seeded Dispatcharr instance to confirm, and bead `zqtjj`'s disposable-instance/seed tooling (`tests/dbas-test-env/`, documented in `docs/testing/dbas-test-env.md`) is the closest existing building block for a repeatable, non-production restore-exercise environment. Neither is currently wired into a schedule or CI job — this is a noted path, not a commitment.

---

## References

- [Backup & Restore overview](../user_guide/backup-restore/backup-overview.md)
- [Restore a backup: user guide](../user_guide/backup-restore/restore-a-backup.md)
- [Troubleshoot a restore](../user_guide/backup-restore/troubleshoot-restore.md)
- ADR-012 (`docs/adr/ADR-012-dbas-absorption-approach.md`): the restore pipeline design
- Threat model (`docs/security/threat_model_dbas_import.md`): restore security controls
