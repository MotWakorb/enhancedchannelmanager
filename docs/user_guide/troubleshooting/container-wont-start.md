# The Container Won't Start

Use this page when the ECM container exits right after it starts, restarts in a loop, or starts but shows a **DATA IS NOT PERSISTENT** warning. It maps each startup (preflight) message to its cause and fix, and it walks through rescuing the data from a container that has no mounted `/config`. The last section covers QNAP Container Station.

## Find the failing line

Every start prints a preflight report to the container log. Read the last forty lines:

```bash
docker logs --tail 40 <container>
```

Each check prints a `✓` when it passes. A `✗` line is a failure, and the container exits without starting. A `!` line is a warning, and the container keeps starting. Find your line below.

| You see | What it means | Go to |
|-|-|-|
| `✗ Required Python packages missing from …` or `✗ Python 3 not found …` | ECM started a Python that is not its own. | [Python packages missing](#python-packages-missing) |
| `✗ Uvicorn launcher not executable: …` | The program that runs ECM is missing or not executable. | [Python packages missing](#python-packages-missing) |
| `! DATA IS NOT PERSISTENT: /config is not a mounted volume.` | No mount at `/config`. ECM starts, but every recreate erases your data. | [No mounted config](#no-mounted-config-rescue-your-data) |
| `! DATA IS NOT PERSISTENT: /config is an in-memory tmpfs mount.` | `/config` is mounted, but in memory. | [No mounted config](#no-mounted-config-rescue-your-data) |
| `✗ Config directory … is not writable`, or `✗ Failed to create config directory …` | The mounted folder refuses ownership changes or writes. | [Config directory problems](#config-directory-problems) |
| `✗ CONFIG_DIR refuses …`, `✗ CONFIG_DIR must …`, or `✗ Config directory … is a symbolic link` | The `CONFIG_DIR` setting points somewhere ECM will not use. | [Config directory problems](#config-directory-problems) |
| `! Port 6100 (HTTP) is already in use` | Something else holds the port. | [Port conflicts](#port-conflicts) |
| `! This container's environment was carried over from an older ECM container.` | An update copied old settings onto the new image. The container still starts. | [Common Issues](common-issues.md#carried-over-from-an-older-ecm-container) |

The preflight checks can all pass and ECM can still stop while it opens its database. Look further down the log for a line that starts with `[DATABASE]`:

| You see | What it means | Go to |
|-|-|-|
| `[DATABASE] Unsupported upgrade path: database predates v0.16.0 …` | Your database was last used by a release older than v0.16.0. | [Upgrading from before v0.16.0](#upgrading-from-before-v0160) |

## Python packages missing

ECM's Python packages live in the image's own virtualenv at `/opt/venv`. This failure means the container ran a different Python, one with none of ECM's packages. Under the `✗` line, preflight prints what it found: the Python it resolved, its `sys.prefix` (ECM's own reports `/opt/venv`), the container's `PATH`, and whether `/opt/venv/bin/python` exists.

The usual cause is an old `PATH` value in the container's environment. A container created before ECM 0.16.0 (the release that introduced `/opt/venv`) carries a `PATH` without `/opt/venv/bin`. When you update that container in place (an "update" or "recreate" in Portainer, Unraid, Watchtower or QNAP Container Station), the tool rebuilds it from the new image but copies the old container's environment variables onto it, so the old `PATH` comes along.

ECM 0.18.1 and later point their startup checks at `/opt/venv` directly, so a stale `PATH` alone no longer stops the start. You can still hit this failure when:

- an older ECM image is in use, or
- a volume is mounted over `/opt/venv`, or
- the image is a custom one whose virtualenv is not at `/opt/venv`.

**Fix:**

1. Remove `PATH` from the container's environment variables (or from `environment:` in your compose file). If `ECM_VERSION`, `GIT_COMMIT` or `RELEASE_CHANNEL` are listed there too, remove them as well. The image supplies the right values.
2. Remove any volume mounted over `/opt/venv`.
3. **Stop and remove the container, then create a new one from the image.** Do not use the platform's Update or Recreate button again: that is the mechanism that carries the old environment forward.
4. Custom image with the virtualenv somewhere else? Set `ECM_PYTHON` and `ECM_UVICORN` to its `python` and `uvicorn`. See the startup variables in the [README](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/README.md).

Back up `/config` before removing a container that has no mount; see [No mounted config](#no-mounted-config-rescue-your-data) first.

**Result:** the log shows `✓ Python … found at /opt/venv/bin/python` and ends with `All preflight checks passed!`.

## Config directory problems

Startup creates `/config`, gives it to the account set by `PUID` and `PGID`, then writes a test file there as that account.

- **`✗ Config directory /config is not writable`** or **`✗ Failed to create config directory`**: the mounted folder would not accept the ownership change or the write. The usual cause is a mount that does not allow it, such as a read-only mount or a network share that maps root to an unprivileged user. Mount a folder on a disk the container can change, or fix the share's permissions, and set `PUID` and `PGID` to the account that should own the files.
- **`✗ CONFIG_DIR refuses …`, `✗ CONFIG_DIR must be an absolute path …`, `✗ CONFIG_DIR must not contain …` or `✗ Config directory … is a symbolic link`**: you set `CONFIG_DIR` to a system directory, a relative path, a path with `.`, `..` or `//` in it, or a symbolic link. Most installs should not set `CONFIG_DIR` at all. If you do, use a dedicated path such as `/data` or `/srv/ecm`, and mount your volume at that same path.

**Result:** the log shows `✓ Config directory is writable`.

## Upgrading from before v0.16.0

Upgrading straight from an ECM release older than v0.16.0 is not supported. v0.16.0 is the release that brings a database that old up to date, so an older installation has to go through it first. ECM refuses the database before it changes anything, so nothing is lost.

1. Stop the container.
2. Change the image to ECM v0.16.0 (the `0.16.0` image tag), keeping the same `/config` mount.
3. Start the container and wait until the ECM web interface loads. That first start updates the database.
4. Stop the container, change the image back to the release you want, and start it again.

Restoring a Full Backup taken before v0.16.0 is refused the same way, and the undo leaves your instance as it was. Restore that backup on ECM v0.16.0 first, then upgrade.

If the log line reads `schema drift detected` and says some missing columns are in every database from v0.16.0 on, an earlier release has already started this database once without bringing it up to date. Restore `/config/journal.db` from a backup taken before that upgrade, then follow the steps above.

**Result:** the log shows `[DATABASE] Initializing journal database` with no `[DATABASE]` error after it, and the web interface loads.

## Port conflicts

ECM listens on port 6100 (HTTP) and 6143 (HTTPS) by default.

- If another program on the host already holds a published port, Docker refuses to start the container and reports that the port is already allocated. That message comes from Docker, not from ECM. Change the left side of the port mapping (for example `6200:6100`), or stop the other program.
- If the container shares the host's network, ECM's own preflight prints `! Port 6100 (HTTP) is already in use` as a warning, and the start then fails when ECM tries to take the port. Change `ECM_PORT` or `ECM_HTTPS_PORT`, or stop the other program.

**Result:** the log shows `✓ Port 6100 (HTTP) is available`.

## No mounted config: rescue your data

If the log says `DATA IS NOT PERSISTENT`, everything ECM stores (settings, the channel database `journal.db`, logos, TLS certificates, backups) is in the container's own writable layer, or in memory. Removing or recreating the container destroys it. Rescue it **before** you fix the mount.

A backup taken in **Settings > Backup & Restore** does not restore ECM accounts, rules or schedules, so copying the whole directory is the safest rescue.

1. **Leave the container running.** Do not stop or remove it. A container started with `--rm` is deleted when it stops, and its data goes with it.
2. **Copy `/config` to durable storage on the host:**

    ```bash
    docker cp <container>:/config ./ecm-config-copy
    ```

    Pick a destination on a disk that survives a reboot. On a QNAP, that means a folder under `/share/`; see [QNAP Container Station](#qnap-container-station).
3. **Verify the copy before you go on:**

    ```bash
    ls -l ./ecm-config-copy/journal.db ./ecm-config-copy/settings.json
    ```

    Both files should be listed with a size above zero. If `journal.db` is missing, stop. Take a backup in **Settings > Backup & Restore** and download it first.
4. **Create the durable folder and put the copy in it:**

    ```bash
    mkdir -p ./config
    cp -a ./ecm-config-copy/. ./config/
    ```

    Do this before the new container's first start. Startup then gives the folder to the `PUID` and `PGID` account.
5. **Remove the old container and create a new one with the mount.** In compose, that is `- ./config:/config` under `volumes:`; with `docker run`, add `-v "$PWD/config":/config` (a named volume such as `ecm-config:/config` also works). Do not use `--rm`. Do not use the platform's in-place Update.
6. **Verify the recovery:**
    - The log shows `✓ Config directory /config is on a mounted volume (data persists across recreates)`.
    - You can sign in with your existing account.
    - **Settings** shows your configuration, and the **Journal** lists your earlier changes.

Keep `./ecm-config-copy` until you have confirmed all of that and taken a fresh backup from the new container.

See [Give ECM a place to keep its data](../getting-started/installation.md#give-ecm-a-place-to-keep-its-data) for how to prevent this on a new install.

## QNAP Container Station

This section comes from a field case on a QNAP NAS that the reporting operator confirmed fixed their container. It has not been re-run against a current ECM release. QNAP adds two traps to the steps above.

**Container Station's Update and Recreate keep the old container's environment.** The reported container was created from an old ECM image, and every later update or recreate carried its `PATH` and `ECM_VERSION` forward. The container ran a current image and reported version `0.8.4-0007`, and its `PATH` had no `/opt/venv/bin`.

**QNAP's `/` and `/root` are a RAM disk, wiped on every reboot.** A backup written there is lost on the next restart, and so is a bind mount pointing there. Use a shared folder under `/share/` for everything you want to keep. Check that it exists:

```bash
ls /share/
```

### Diagnose

Run these over SSH on the NAS. Replace `<container>` with your container's name and `<image>` with the ECM image it runs.

1. **Back up first**, to a path under `/share/`, never `~` or `/root`:

    ```bash
    docker cp <container>:/config /share/<shared-folder>/ecm-config-copy
    ls -l /share/<shared-folder>/ecm-config-copy/journal.db
    ```

2. **Look at the environment the container inherited:**

    ```bash
    docker inspect <container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(PATH|ECM_VERSION)='
    ```

    A `PATH` that does not start with `/opt/venv/bin`, or an `ECM_VERSION` far older than the image you pulled, proves the container carried its environment over from an older one.
3. **Check that the image itself is healthy:**

    ```bash
    docker run --rm --entrypoint /bin/sh <image> -c 'echo $PATH; python3 -c "import fastapi; print(1)"'
    ```

    The `PATH` should start with `/opt/venv/bin`, and the command should end with `1`. If it does, the image is fine and the container's environment is the problem.
4. **Check whether `/config` has a mount:**

    ```bash
    docker inspect <container> --format '{{json .Mounts}}'
    ```

    `[]` means no mounts at all: everything ECM stored is in the container's writable layer. The reported container showed exactly this.

### Fix

1. **Stop and remove the container.** In Container Station, remove the container itself, not just its image. Do not use **Update** or **Recreate**, which keep the stale environment.
2. **Put the backup into the host folder** you will mount, under `/share/`, before the new container's first start:

    ```bash
    mkdir -p /share/<shared-folder>/ecm/config
    cp -a /share/<shared-folder>/ecm-config-copy/. /share/<shared-folder>/ecm/config/
    ```

3. **Create a new container from the image.** Containers created in the Container Station interface have no `/config` mount unless you add one: add a shared-folder volume that maps `/share/<shared-folder>/ecm/config` to `/config` in the container. Leave `PATH`, `ECM_VERSION`, `GIT_COMMIT` and `RELEASE_CHANNEL` out of the environment variables.
4. **Verify:**

    ```bash
    docker inspect <container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(PATH|ECM_VERSION)='
    ```

    `PATH` now starts with `/opt/venv/bin`, and `ECM_VERSION` shows the build you pulled. The container log shows the `on a mounted volume` line, and your account, settings and Journal are back.

## Going deeper

- [Common Issues](common-issues.md): the same preflight messages with their full sample output, plus the Dispatcharr connection checks.
- [Install ECM](../getting-started/installation.md#give-ecm-a-place-to-keep-its-data): how to mount `/config` on a new install.
- [First run](../getting-started/first-run.md#what-the-preflight-checks-tell-you): the healthy preflight report, line by line.
- [Backup & Restore](../backup-restore/index.md): taking and verifying a backup.
- [`README.md`](https://github.com/MotWakorb/enhancedchannelmanager/blob/main/README.md): the `CONFIG_DIR`, `ECM_PYTHON` and `ECM_UVICORN` startup variables.
