# Runbook: Container Preflight Failure

> The ECM container exits at startup with a `✗` preflight line, or starts with a `DATA IS NOT PERSISTENT` warning. This runbook covers the interpreter failures, the stale-environment cause, the supported override, and the rescue of a container that has no mounted `/config`.

- **Severity**: P3 (ECM is down for the operator who hit it; no shared service is affected)
- **Owner**: SRE
- **Last reviewed**: 2026-12-12
- **Related beads**: `enhancedchannelmanager-mevqr`, `enhancedchannelmanager-7iblv`, `enhancedchannelmanager-0oi96`, `enhancedchannelmanager-v7n0d`, `enhancedchannelmanager-ebl4n`

## Alert / Trigger

Manual trigger. There is no alert. An operator reports that the container will not start, restarts in a loop, or reports the wrong version. The evidence is in the container log:

```bash
docker logs --tail 60 <container>
```

Trigger lines (printed by `backend/entrypoint.sh`):

- `✗ Required Python packages missing from <path>`
- `✗ Python 3 not found (tried: <path>)`
- `✗ Uvicorn launcher not executable: <path>`
- `✗ Application module failed to load`
- `! DATA IS NOT PERSISTENT: ...` (advisory: the container starts)
- `! This container's environment was carried over from an older ECM container.` (advisory)

## Symptoms

- The container exits right after start and the last log line is `Preflight checks failed! See errors above.`
- Or the container runs, but `/api/health` reports a version that is not the one you pulled.
- Or the container runs, and every recreate resets ECM to its first-run state.

Operator-facing walkthrough: [The Container Won't Start](../user_guide/troubleshooting/container-wont-start.md).

## Diagnosis

1. Read the first `✗` line in the log. Then read the diagnostics block under it (indented, starting `ECM started the wrong Python, or could not start one`). It prints the resolved Python and uvicorn, `sys.prefix`, the container's `PATH`, `PYTHONHOME`, `PYTHONPATH`, `VIRTUAL_ENV`, and whether `/opt/venv/bin/python` exists.
2. If `sys.prefix` is not `/opt/venv`, ECM ran a Python that is not its own. Go to step 3.
3. If `/opt/venv/bin/python` says `MISSING`, the image virtualenv is not where ECM expects it, or a volume is mounted over `/opt/venv`. Go to Resolution B.
4. If `/opt/venv/bin/python` says `present`, the interpreter was picked by a stale override. Check the container's environment:

    ```bash
    docker inspect <container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(PATH|ECM_VERSION|ECM_PYTHON|ECM_UVICORN|PYTHONHOME|PYTHONPATH|VIRTUAL_ENV)='
    ```

    A `PATH` with no `/opt/venv/bin`, or an `ECM_VERSION` older than the image, means an update tool (Portainer, Unraid, Watchtower, QNAP Container Station) copied the old container's environment onto the new image. This is the usual case for a container first created before 0.16.0, when `/opt/venv` was introduced. Go to Resolution A.
5. If `ECM_PYTHON` or `ECM_UVICORN` is set, check the log for `! ECM_PYTHON=<value> is not executable`. That line means the override was ignored and ECM fell back to `python3` on `PATH`. Go to Resolution C.
6. To confirm the image itself is healthy (rules out a bad pull):

    ```bash
    docker run --rm --entrypoint /bin/sh <image> -c 'echo $PATH; python3 -c "import fastapi; print(1)"'
    ```

    Expected: a `PATH` starting `/opt/venv/bin`, then `1`. If this fails, the image is bad: pull it again, and escalate if it still fails.
7. If the log shows `DATA IS NOT PERSISTENT` and the operator has data, **do not remove or recreate anything yet.** Go to Resolution D first.

Escalate instead of continuing if the image check in step 6 fails after a fresh pull, or if the operator cannot copy `/config` out of a running container that holds data they need.

## Resolution

### A. Stale inherited environment (the usual case)

1. If the container holds data and has no mount, do Resolution D first.
2. Remove `PATH`, `ECM_VERSION`, `GIT_COMMIT` and `RELEASE_CHANNEL` from the container's environment variables (or from `environment:` in compose). The image supplies them.
3. Stop and remove the container, then create a new one from the image. Do not use the platform's Update or Recreate, which carries the environment forward again.
4. Verify:

    ```bash
    docker logs --tail 40 <container> | grep -E 'Python .* found at|All preflight checks passed'
    docker inspect <container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(PATH|ECM_VERSION)='
    ```

    Expected: `✓ Python 3.x.y found at /opt/venv/bin/python`, `All preflight checks passed!`, a `PATH` starting `/opt/venv/bin`, and an `ECM_VERSION` matching the pulled build.

### B. The virtualenv is missing or shadowed

1. Remove any volume or bind mount over `/opt/venv`.
2. Recreate the container from a freshly pulled image. Verify as in A.

### C. Custom image or a wrong override (the supported override path)

`ECM_PYTHON` and `ECM_UVICORN` exist for a custom image whose virtualenv is not at `/opt/venv`. Their defaults are `/opt/venv/bin/python` and `/opt/venv/bin/uvicorn`; if the default is not executable, startup falls back to `python3` / `uvicorn` on `PATH`.

1. Custom image: set both variables to that image's `python` and `uvicorn`, as full paths.
2. Stock image: remove both variables and recreate.
3. Verify: the log no longer prints `is not executable`, and the success lines name the paths you set.

Both are documented with `CONFIG_DIR` in the [README](../../README.md) startup variables. `ECM_MOUNTINFO` is not an operator setting; do not set it or document it.

### D. Container has no mounted `/config` (rescue first)

Follow [No mounted config: rescue your data](../user_guide/troubleshooting/container-wont-start.md#no-mounted-config-rescue-your-data): copy `/config` out of the running container with `docker cp`, verify `journal.db` in the copy, put the copy in the host folder you will mount, recreate with the mount, and verify the `on a mounted volume` line. On QNAP, every path must be under `/share/`; see the [QNAP section](../user_guide/troubleshooting/container-wont-start.md#qnap-container-station).

## Escalation

If the above does not resolve within one working session:

- Open a GitHub issue, or ask in the project Discord.
- Provide: ECM image tag and digest, the full preflight block from `docker logs`, the `docker inspect` environment output from Diagnosis step 4, the output of the image check in step 6, and the platform (Docker, Portainer, Unraid, QNAP Container Station).

## Post-incident

- [ ] Confirm the operator's data survived: sign in, check **Settings** and the **Journal**.
- [ ] Open a bead for root-cause investigation if the cause was not a stale environment, a shadowed virtualenv or a wrong override.
- [ ] Update this runbook with anything that was unclear or missing.

## References

- `backend/entrypoint.sh`: the preflight source (interpreter pin, diagnostics, persistence check).
- [README](../../README.md): startup variables (`CONFIG_DIR`, `ECM_PYTHON`, `ECM_UVICORN`, `PATH`, `ECM_VERSION`).
- [Install ECM](../user_guide/getting-started/installation.md#give-ecm-a-place-to-keep-its-data) and [First run](../user_guide/getting-started/first-run.md#what-the-preflight-checks-tell-you): prevention.
