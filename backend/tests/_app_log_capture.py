"""Capture log output through the handlers the running app installs.

``main.py`` sets up logging at import time: ``install_safe_logging`` (the
record factory), ``install_ring_buffer`` (the debug-bundle buffer, plain text
format), ``install_json_logging`` (the console JSON handler that becomes the
container log), ``install_log_redaction`` and, at startup,
``install_persistent_json_logging`` (the ``ecm.log`` file). All three sinks
scrub credentials (enhancedchannelmanager-f88y3.29), each on its own path, so
a test that asserts a secret never reaches the logs has to read all three; a
``caplog`` check covers none of them exactly.

Import the fixture into a test module with::

    from tests._app_log_capture import app_log_sinks  # noqa: F401
"""
import io
import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

import log_utils
import observability


@dataclass
class AppLogSinks:
    console: io.StringIO
    ring: log_utils.RingBufferHandler
    config_dir: Path

    def persistent_text(self) -> str:
        logs = self.config_dir / "logs"
        return "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(logs.glob("ecm.log*"))
        )

    def sinks(self) -> dict:
        """Every sink's full text, keyed by sink name."""
        return {
            "console": self.console.getvalue(),
            "ring_buffer": "\n".join(self.ring.get_lines()),
            "persistent": self.persistent_text(),
        }


@pytest.fixture
def app_log_sinks(tmp_path):
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_filters = root.filters[:]
    saved_level = root.level
    saved_factory = logging.getLogRecordFactory()
    saved_ring = log_utils._ring_handler
    log_utils._reset_file_logging_for_tests()

    log_utils.install_safe_logging()
    log_utils.install_ring_buffer()
    ring = log_utils._ring_handler
    observability.install_json_logging(level=logging.DEBUG)
    log_utils.install_log_redaction()
    console = io.StringIO()
    for handler in root.handlers:
        if getattr(handler, "_ecm_json_handler", False):
            handler.setStream(console)
    assert log_utils.install_persistent_json_logging(
        tmp_path, max_bytes=1024 * 1024, backup_count=1,
    ) is not None

    try:
        yield AppLogSinks(console=console, ring=ring, config_dir=tmp_path)
    finally:
        log_utils._reset_file_logging_for_tests()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        for log_filter in root.filters[:]:
            root.removeFilter(log_filter)
        for handler in saved_handlers:
            root.addHandler(handler)
        for log_filter in saved_filters:
            root.addFilter(log_filter)
        root.setLevel(saved_level)
        logging.setLogRecordFactory(saved_factory)
        log_utils._ring_handler = saved_ring
