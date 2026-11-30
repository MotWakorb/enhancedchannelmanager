"""Container persistence and interpreter diagnostics for ``/api/health``.

Bead enhancedchannelmanager-02w5y (split from 4ysp0 item 3). The entrypoint
already warns about an unmounted ``CONFIG_DIR`` and a wrong interpreter, but
only in the startup log, which an operator reads least at the moment it
matters (a Portainer "Recreate" that looked successful). This surfaces the same
two facts where the UI can show them.

The entrypoint cannot hand its answer to the app without a new persistence
mechanism (an environment value inherited across an image update is exactly
the stale-state bug it repairs elsewhere), so the app recomputes from the same
source of truth: the kernel's mount table and ``sys.prefix``.

ONLY CLASSIFICATIONS LEAVE THIS MODULE. Never a path, a mount source, a
filesystem type or an environment value. They are served by the authenticated
``GET /api/health/container``, never by the public ``/api/health``.
"""
from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache

from config import CONFIG_DIR

logger = logging.getLogger(__name__)

MOUNTINFO_PATH = "/proc/self/mountinfo"

#: The virtualenv the image builds (``VENV_BIN=/opt/venv/bin`` in entrypoint.sh).
IMAGE_VENV_PREFIX = "/opt/venv"

#: volume  - disk-backed mount (bind mount or named volume): data persists
#: memory  - tmpfs or ramfs: data is deleted on every restart
#: layer   - no mount: the container's own writable layer, deleted on recreate
#: unknown - the mount table could not be read
CONFIG_STORAGE_LABELS = ("volume", "memory", "layer", "unknown")

#: image_venv - running under the image's own virtualenv
#: other      - any other interpreter environment (dev checkout, system Python)
#: unknown    - the diagnostic itself failed (published by the route, never computed here)
INTERPRETER_LABELS = ("image_venv", "other", "unknown")


def _unescape(field: str) -> str:
    """Decode the kernel's ``\\NNN`` octal escapes (space, tab, newline, backslash)."""
    out: list[str] = []
    i = 0
    while i < len(field):
        code = field[i + 1:i + 4]
        if field[i] == "\\" and len(code) == 3 and all(c in "01234567" for c in code):
            out.append(chr(int(code, 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def classify_config_storage(config_dir: str, mountinfo_path: str = MOUNTINFO_PATH) -> str:
    """Classify the storage under ``config_dir``; mirrors ``config_dir_storage`` in entrypoint.sh."""
    try:
        with open(mountinfo_path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return "unknown"

    best_len = -1
    best_type = ""
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        mount_point = _unescape(fields[4])
        if mount_point == "/":
            continue
        if mount_point != config_dir and not config_dir.startswith(mount_point + "/"):
            continue
        fstype = ""
        if "-" in fields[6:]:
            sep = fields.index("-", 6)
            fstype = fields[sep + 1] if sep + 1 < len(fields) else ""
        # A later line on the same (or a nearer) mount point sits on top.
        if len(mount_point) >= best_len:
            best_len = len(mount_point)
            best_type = fstype

    if best_len < 0:
        return "layer"
    if best_type in ("tmpfs", "ramfs"):
        return "memory"
    return "volume"


def classify_interpreter(prefix: str) -> str:
    """Return ``image_venv`` when ``prefix`` is the image's virtualenv, else ``other``."""
    return "image_venv" if prefix == IMAGE_VENV_PREFIX else "other"


@lru_cache(maxsize=1)
def container_metadata() -> dict:
    """The classifications ``/api/health`` publishes. Cached: neither can change in-process."""
    try:
        storage = classify_config_storage(os.path.realpath(str(CONFIG_DIR)), MOUNTINFO_PATH)
    except Exception as exc:  # health must never fail on a diagnostic
        logger.warning("[HEALTH] Config storage classification failed: %s", type(exc).__name__)
        storage = "unknown"
    return {
        "config_storage": storage,
        "interpreter": classify_interpreter(sys.prefix),
    }


__all__ = [
    "CONFIG_DIR",
    "CONFIG_STORAGE_LABELS",
    "INTERPRETER_LABELS",
    "MOUNTINFO_PATH",
    "classify_config_storage",
    "classify_interpreter",
    "container_metadata",
]
