"""Debug-bundle artifacts never outlive their job (bead pdkke).

About 620 ``/tmp/ecm-debug-bundle-*.tar.gz`` files built up on the dev host.
The writer is ``routers.channel_pipeline._persist_debug_bundle``, which wrote
each finished bundle to the system temp directory from a worker thread. A job
cancelled while that thread was writing (the event loop closing at the end of
a test, or ECM shutting down) lost the path, so the file stayed forever; and a
restart lost every completed job still waiting for download.

Now the path exists before the write starts and a cancelled or failed persist
removes it; shutdown discards every job (and its artifact); and startup, plus
each new bundle request, removes artifacts left in the temp directory long
after any job could still own them. These tests redirect the temp directory to
``tmp_path`` and check it is empty afterwards.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import time
from unittest.mock import patch

import pytest

from routers import channel_pipeline as router_module

PAYLOAD = b"\x1f\x8bpdkke-bundle"


@pytest.fixture
def bundle_dir(tmp_path, monkeypatch, debug_bundle_admin):
    directory = tmp_path / "tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    router_module._clear_debug_bundle_jobs_for_tests()
    yield directory
    router_module._clear_debug_bundle_jobs_for_tests()


def _bundles(directory) -> list[str]:
    return sorted(n for n in os.listdir(directory) if n.startswith("ecm-debug-bundle-"))


class _FsyncGate:
    """Hold the artifact write at its fsync, in its worker thread."""

    def __init__(self, directory, monkeypatch):
        self._directory = str(directory)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.left = threading.Event()
        self._real = os.fsync
        monkeypatch.setattr(os, "fsync", self._fsync)

    def _fsync(self, fd):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            target = ""
        if target.startswith(self._directory):
            self.entered.set()
            self.release.wait(10)
            try:
                return self._real(fd)
            finally:
                self.left.set()
        return self._real(fd)


async def _wait_for(event: threading.Event) -> None:
    deadline = time.monotonic() + 10
    while not event.is_set():
        assert time.monotonic() < deadline, "the artifact write never reached its fsync"
        await asyncio.sleep(0.005)


async def _start_job(async_client) -> tuple[str, asyncio.Task]:
    """Start a bundle job and return its task.

    A finished task leaves ``_BACKGROUND_TASKS`` at once, so the caller must
    keep the job running until this returns: hold the patched build on an
    ``asyncio.Event``, or the artifact write at its fsync (``_FsyncGate``).
    """
    response = await async_client.post("/api/auto-creation/debug-bundle")
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    tasks = [t for t in router_module._BACKGROUND_TASKS if t.get_name() == f"debug-bundle-{job_id}"]
    assert len(tasks) == 1, "the job finished before the test held it: %r" % tasks
    return job_id, tasks[0]


@pytest.mark.asyncio
async def test_a_job_cancelled_while_its_artifact_is_written_leaves_no_file(
    async_client, bundle_dir, monkeypatch,
):
    gate = _FsyncGate(bundle_dir, monkeypatch)

    async def build():
        return "ecm-debug-bundle.tar.gz", PAYLOAD

    with patch("routers.channel_pipeline._build_debug_bundle", side_effect=build):
        _job_id, task = await _start_job(async_client)
        await _wait_for(gate.entered)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.release.set()
        await _wait_for(gate.left)
        # Let the worker thread close its descriptor.
        await asyncio.sleep(0.05)

    assert _bundles(bundle_dir) == []


@pytest.mark.asyncio
async def test_a_job_discarded_while_its_artifact_is_written_leaves_no_file(
    async_client, bundle_dir, monkeypatch,
):
    gate = _FsyncGate(bundle_dir, monkeypatch)

    async def build():
        return "ecm-debug-bundle.tar.gz", PAYLOAD

    with patch("routers.channel_pipeline._build_debug_bundle", side_effect=build):
        _job_id, task = await _start_job(async_client)
        await _wait_for(gate.entered)
        router_module._clear_debug_bundle_jobs_for_tests()
        gate.release.set()
        await asyncio.wait_for(task, timeout=10)

    assert _bundles(bundle_dir) == []


@pytest.mark.asyncio
async def test_a_downloaded_bundle_leaves_no_file(async_client, bundle_dir):
    # Held until the task is found: an unheld build can finish, and leave
    # _BACKGROUND_TASKS, before _start_job looks for it.
    gate = asyncio.Event()

    async def build():
        await gate.wait()
        return "ecm-debug-bundle.tar.gz", PAYLOAD

    with patch("routers.channel_pipeline._build_debug_bundle", side_effect=build):
        job_id, task = await _start_job(async_client)
        gate.set()
        await asyncio.wait_for(task, timeout=10)
        assert len(_bundles(bundle_dir)) == 1
        response = await async_client.get(f"/api/auto-creation/debug-bundle/{job_id}")

    assert response.status_code == 200
    assert response.content == PAYLOAD
    assert _bundles(bundle_dir) == []


def test_discarding_every_job_removes_every_artifact(bundle_dir):
    """What shutdown runs."""
    paths = []
    for index in range(2):
        job = router_module._DebugBundleJob(owner_key="user:1")
        job.status = "completed"
        job.artifact_path = router_module._persist_debug_bundle(PAYLOAD)
        router_module._DEBUG_BUNDLE_JOBS[f"pdkke-{index}"] = job
        paths.append(job.artifact_path)
    assert len(_bundles(bundle_dir)) == 2

    router_module.discard_debug_bundle_jobs()

    assert router_module._DEBUG_BUNDLE_JOBS == {}
    assert _bundles(bundle_dir) == []


def _aged(path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def test_the_orphan_sweep_removes_only_old_bundle_files(bundle_dir, tmp_path):
    old = bundle_dir / "ecm-debug-bundle-old12345.tar.gz"
    fresh = bundle_dir / "ecm-debug-bundle-fresh123.tar.gz"
    unrelated = bundle_dir / "something-else.tar.gz"
    outside = tmp_path / "outside.txt"
    link = bundle_dir / "ecm-debug-bundle-link1234.tar.gz"
    for path in (old, fresh, unrelated):
        path.write_bytes(PAYLOAD)
    outside.write_text("keep me")
    os.symlink(outside, link)
    long_ago = router_module._DEBUG_BUNDLE_ORPHAN_AGE_SECONDS + 60
    for path in (old, unrelated, link):
        _aged(path, long_ago)
    _aged(outside, long_ago)

    removed = router_module.sweep_orphaned_debug_bundles()

    assert removed == 1
    assert not old.exists()
    assert fresh.exists() and unrelated.exists()
    # A link is never followed or removed: only regular files ECM wrote.
    assert link.is_symlink() and outside.read_text() == "keep me"


def test_an_orphan_is_older_than_any_live_job_could_be():
    assert router_module._DEBUG_BUNDLE_ORPHAN_AGE_SECONDS >= 2 * router_module._DEBUG_BUNDLE_JOB_TTL_SECONDS


@pytest.mark.asyncio
async def test_a_new_bundle_request_sweeps_orphans(async_client, bundle_dir):
    orphan = bundle_dir / "ecm-debug-bundle-orphan12.tar.gz"
    orphan.write_bytes(PAYLOAD)
    _aged(orphan, router_module._DEBUG_BUNDLE_ORPHAN_AGE_SECONDS + 60)
    gate = asyncio.Event()

    async def build():
        await gate.wait()
        return "ecm-debug-bundle.tar.gz", PAYLOAD

    with patch("routers.channel_pipeline._build_debug_bundle", side_effect=build):
        _job_id, task = await _start_job(async_client)
        assert not orphan.exists()
        gate.set()
        await asyncio.wait_for(task, timeout=10)


def test_startup_sweeps_orphaned_bundles():
    """Wiring, read from the source as test_4khr9 does for its own startup sweep:
    running the whole startup hook here would need most of ECM patched out."""
    import inspect

    import main

    assert "sweep_orphaned_debug_bundles()" in inspect.getsource(main.startup_event)


@pytest.mark.asyncio
async def test_app_shutdown_deletes_waiting_artifacts(bundle_dir):
    from unittest.mock import AsyncMock

    import main

    job = router_module._DebugBundleJob(owner_key="user:1")
    job.status = "completed"
    job.artifact_path = router_module._persist_debug_bundle(PAYLOAD)
    router_module._DEBUG_BUNDLE_JOBS["pdkke-shutdown"] = job
    assert len(_bundles(bundle_dir)) == 1

    with patch("task_engine.begin_engine_shutdown", new=AsyncMock()), \
         patch("tls.https_server.stop_https_server", new=AsyncMock()), \
         patch("task_engine.stop_engine", new=AsyncMock()), \
         patch("services.version_check.stop_version_check_loop"), \
         patch("tls.renewal.renewal_manager"), \
         patch("alert_methods.flush_pending_alerts", new=AsyncMock()), \
         patch("concurrency.shutdown_cpu_pool"), \
         patch("main.get_tracker", return_value=None), \
         patch("main.get_prober", return_value=None):
        await main.shutdown_event()

    assert router_module._DEBUG_BUNDLE_JOBS == {}
    assert _bundles(bundle_dir) == []
