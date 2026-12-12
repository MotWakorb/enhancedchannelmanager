"""Clean-shutdown marker for the Channel Pipeline crash sentinel (GH #1206).

The startup crash sentinel in ``task_engine`` treats a Channel Pipeline run
left ``running`` as evidence of a hard kill (an out-of-memory kill, a crash, a
power loss) and trips the run-on-refresh circuit breaker so a run that keeps
killing ECM cannot loop. A graceful stop (``docker stop``, a Watchtower image
update) used to end in the same state, because the stop timeout killed the
process while it waited for the run.

Graceful shutdown now records every unfinished run as ``interrupted`` and only
then writes this marker. At the next startup the sentinel reads and deletes the
marker before anything else can run:

- Marker present: a run still ``running`` that started before the marker's
  ``shutdown_at`` belonged to the process that shut down cleanly. It is
  recorded as ``interrupted`` and the breaker is left alone.
- Marker absent: behaviour is unchanged. The run is ``abandoned`` and the
  breaker trips.
- Marker left over from an earlier clean shutdown (its deletion failed): a run
  that started after ``shutdown_at`` belongs to a later process, so it is
  still treated as a crash. A stale marker can never hide a real crash.

The marker lives in ``CONFIG_DIR`` beside ``settings.json``, which holds the
persisted breaker flag, so both share one volume. ECM runs a single uvicorn
worker (``--workers 1`` in ``entrypoint.sh``), so one marker per process is
enough.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

MARKER_FILENAME = ".clean_shutdown.json"


def marker_path() -> Path:
    """Return the marker location, read from ``config.CONFIG_DIR`` at call time.

    Returns:
        ``CONFIG_DIR / MARKER_FILENAME``.
    """
    from config import CONFIG_DIR

    return Path(CONFIG_DIR) / MARKER_FILENAME


def write_marker(shutdown_at: datetime, path: Path | None = None) -> bool:
    """Atomically write the clean-shutdown marker.

    Args:
        shutdown_at: Naive UTC time the unfinished runs were recorded. Runs
            that started after it are not covered by the marker.
        path: Marker location; defaults to :func:`marker_path`.

    Returns:
        True when the marker reached disk, False when the write failed (the
        failure is logged; the next startup then treats leftovers as a crash).
    """
    target = path or marker_path()
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    payload = json.dumps({"shutdown_at": shutdown_at.isoformat(), "pid": os.getpid()})
    try:
        with open(temporary, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
        return True
    except OSError as error:
        logger.warning(
            "[SHUTDOWN] Could not write the clean-shutdown marker (%s); the next "
            "startup will treat any unfinished Channel Pipeline run as a crash",
            type(error).__name__,
        )
        try:
            temporary.unlink()
        except OSError:
            pass
        return False


def consume_marker(path: Path | None = None) -> datetime | None:
    """Read and delete the clean-shutdown marker.

    Deleted whether or not it parses, so a marker is honoured by at most one
    startup.

    Args:
        path: Marker location; defaults to :func:`marker_path`.

    Returns:
        The recorded ``shutdown_at`` (naive UTC), or None when the marker is
        absent or unreadable.
    """
    target = path or marker_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        logger.warning(
            "[SHUTDOWN] Could not read the clean-shutdown marker (%s); treating "
            "the previous stop as unclean", type(error).__name__,
        )
        raw = None
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.warning(
            "[SHUTDOWN] Could not delete the clean-shutdown marker (%s); a later "
            "crash is still detected because the marker only covers runs that "
            "started before it was written", type(error).__name__,
        )
    if raw is None:
        return None
    try:
        document = json.loads(raw)
        shutdown_at = datetime.fromisoformat(document["shutdown_at"])
    except (ValueError, KeyError, TypeError) as error:
        logger.warning(
            "[SHUTDOWN] Ignoring a malformed clean-shutdown marker (%s)",
            type(error).__name__,
        )
        return None
    if shutdown_at.tzinfo is not None:
        logger.warning("[SHUTDOWN] Ignoring a clean-shutdown marker with a timezone")
        return None
    return shutdown_at
