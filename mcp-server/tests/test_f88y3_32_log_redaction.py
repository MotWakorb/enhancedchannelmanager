"""The MCP server's logs and crash output are scrubbed of credentials.

Bead enhancedchannelmanager-f88y3.32. The server holds the ECM API keys and
relays tool errors, but logged through a plain ``logging.basicConfig``
handler and let Python print uncaught tracebacks raw: its container log was
the one ECM log nothing scrubbed. These tests read what reaches stderr from a
real process that imports ``server``, plus the scrubber and the key
registration directly. Parity with the backend's rules is pinned in
``backend/tests/unit/test_f88y3_32_mcp_log_redaction_parity.py``.

The secrets are built from patterned parts (the repo pytest conventions).
"""
import io
import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

import config
import log_redaction

MCP_DIR = Path(__file__).resolve().parents[1]

BOT_SECRET = "Mc" * 9 + "Pb" * 9
BOT_URL = "https://api.telegram.org/bot" + "320032003:" + BOT_SECRET + "/sendMessage"
WEBHOOK_SECRET = "Mw" * 17 + "-" + "Hk" * 16
WEBHOOK_URL = "https://discord.com/api/webhooks/" + "4" * 18 + "/" + WEBHOOK_SECRET
USERINFO_SECRET = "Mu" * 6 + "32"
USERINFO_URL = "http://operator:" + USERINFO_SECRET + "@provider.example:8080/get.php"
QUERY_SECRET = "Mq" * 6 + "32"
QUERY_URL = "http://provider.example/get.php?username=operator&password=" + QUERY_SECRET
XC_SECRET = "Mx" * 6 + "32"
XC_URL = "http://provider.example/live/operator/" + XC_SECRET + "/1001.ts"
BEARER_SECRET = "Mb" * 12 + "32"
API_KEY_SECRET = "Ma" * 10 + "32"

SECRETS = {
    "bot token": BOT_SECRET,
    "webhook token": WEBHOOK_SECRET,
    "basic-auth password": USERINFO_SECRET,
    "query password": QUERY_SECRET,
    "xtream password": XC_SECRET,
    "bearer token": BEARER_SECRET,
    "api key": API_KEY_SECRET,
}
LEAKY_TEXT = " ".join([
    "bot=" + BOT_URL,
    "hook=" + WEBHOOK_URL,
    "src=" + USERINFO_URL,
    "m3u=" + QUERY_URL,
    "stream=" + XC_URL,
    "Authorization: Bearer " + BEARER_SECRET,
    '{"api_key": "' + API_KEY_SECRET + '"}',
])


def _leaked(text: str) -> list:
    return sorted(name for name, value in SECRETS.items() if value in text)


def test_redact_text_removes_every_shape_and_keeps_the_hosts():
    redacted = log_redaction.redact_text(LEAKY_TEXT)

    assert _leaked(redacted) == []
    for kept in ("api.telegram.org", "discord.com/api/webhooks/" + "4" * 18,
                 "provider.example:8080/get.php", "username=", "/1001.ts"):
        assert kept in redacted


def test_redact_text_leaves_clean_text_unchanged():
    clean = "[MCP] GET /api/channels failed: 404 Not Found — http://ecm:6100/api/channels?page=2"
    assert log_redaction.redact_text(clean) == clean


@pytest.fixture
def isolated_root():
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    root.handlers[:] = []
    try:
        yield root
    finally:
        log_redaction.uninstall_crash_hooks()
        logging.captureWarnings(False)
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


def test_install_logging_scrubs_every_root_handler(isolated_root):
    log_redaction.install_logging()
    stream = io.StringIO()
    [handler] = [h for h in isolated_root.handlers if getattr(h, "_ecm_mcp_console", False)]
    handler.setStream(stream)

    logging.getLogger("tools.f88y3_32").error("[F88Y3-32] tool failed: %s", LEAKY_TEXT)
    try:
        raise RuntimeError("[F88Y3-32] exc " + LEAKY_TEXT)
    except RuntimeError:
        logging.getLogger("tools.f88y3_32").exception("[F88Y3-32] with traceback")

    text = stream.getvalue()
    assert "[F88Y3-32] tool failed" in text and "[F88Y3-32] with traceback" in text
    assert "Traceback" in text and "RuntimeError" in text
    assert _leaked(text) == []


def test_format_error_writes_a_withheld_line_not_the_raw_arguments(isolated_root, capsys):
    log_redaction.install_logging()
    stream = io.StringIO()
    [handler] = [h for h in isolated_root.handlers if getattr(h, "_ecm_mcp_console", False)]
    handler.setStream(stream)

    logging.getLogger("tools.f88y3_32").error("[F88Y3-32] %s %s", LEAKY_TEXT)  # one arg short

    assert "log message withheld" in stream.getvalue()
    assert _leaked(stream.getvalue() + capsys.readouterr().err) == []


def test_reading_the_keys_registers_them_with_the_scrubber(tmp_path):
    public_key = "pub" + "Kq" * 16
    backend_key = "bk" + "Zr" * 16
    confirmation_key = "ck" + "Yt" * 16
    key_file = tmp_path / "api-key"
    key_file.write_text(public_key)
    os.chmod(key_file, 0o600)
    service_file = tmp_path / "mcp-service.json"
    service_file.write_text(json.dumps({"backend_key": backend_key, "confirmation_key": confirmation_key}))
    os.chmod(service_file, 0o600)

    with patch("config.MCP_KEY_FILE", key_file), patch("config.MCP_SERVICE_FILE", service_file):
        assert config.get_mcp_api_key() == public_key
        assert config.get_mcp_backend_credentials() == (backend_key, confirmation_key)

    redacted = log_redaction.redact_text(
        "keys %s %s %s" % (public_key, backend_key, confirmation_key)
    )
    assert public_key not in redacted
    assert backend_key not in redacted
    assert confirmation_key not in redacted


def test_main_runs_uvicorn_without_its_own_unscrubbed_log_config():
    import server

    with patch("uvicorn.run") as run:
        server.main()

    assert run.call_args.kwargs["log_config"] is None


# --- a real process that imports the server ---------------------------------


def _run(body: str, tmp_path: Path) -> subprocess.CompletedProcess:
    script = "LEAKY = %r\nimport server, logging, threading\n" % LEAKY_TEXT + textwrap.dedent(body)
    env = dict(os.environ, MCP_SECRETS_DIR=str(tmp_path))
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=MCP_DIR, env=env, capture_output=True, text=True, timeout=120,
    )


def test_server_process_log_lines_are_scrubbed(tmp_path):
    result = _run(
        """
        logging.getLogger("tools.f88y3_32").error("[F88Y3-32] relayed: %s", LEAKY)
        logging.getLogger("uvicorn.error").error("[F88Y3-32] uvicorn: %s", LEAKY)
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert "[F88Y3-32] relayed" in result.stderr and "[F88Y3-32] uvicorn" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_server_process_crash_keeps_exit_status_and_is_scrubbed(tmp_path):
    result = _run('raise RuntimeError("[F88Y3-32] crash " + LEAKY)\n', tmp_path)

    assert result.returncode == 1
    assert "Process dying" in result.stderr
    assert "RuntimeError" in result.stderr and "[F88Y3-32] crash" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_server_process_thread_crash_is_scrubbed(tmp_path):
    result = _run(
        """
        def crash():
            raise RuntimeError("[F88Y3-32] worker " + LEAKY)
        worker = threading.Thread(target=crash, name="worker-32")
        worker.start()
        worker.join()
        print("still running")
        """,
        tmp_path,
    )

    assert result.returncode == 0
    assert "still running" in result.stdout
    assert "worker-32" in result.stderr and "[F88Y3-32] worker" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


# --- security review of 0252 --------------------------------------------------


def test_server_process_crash_with_a_failing_log_call_prints_no_raw_traceback(tmp_path):
    result = _run(
        """
        class Broken(logging.Filter):
            def filter(self, record):
                raise RuntimeError("filter broke")
        logging.getLogger("ecm_mcp.crash").addFilter(Broken())
        raise ValueError("[F88Y3-32] broken log " + LEAKY)
        """,
        tmp_path,
    )

    assert result.returncode == 1
    assert "Error in sys.excepthook" not in result.stderr
    assert "ValueError" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_server_process_thread_crash_with_a_failing_log_call_is_clean(tmp_path):
    result = _run(
        """
        class Broken(logging.Filter):
            def filter(self, record):
                raise RuntimeError("filter broke")
        logging.getLogger("ecm_mcp.crash").addFilter(Broken())
        def crash():
            raise ValueError("[F88Y3-32] broken thread " + LEAKY)
        worker = threading.Thread(target=crash, name="worker-32")
        worker.start()
        worker.join()
        """,
        tmp_path,
    )

    assert result.returncode == 0
    assert "ValueError" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_server_process_warnings_are_logged_scrubbed(tmp_path):
    result = _run(
        """
        import warnings
        warnings.warn("[F88Y3-32] warning " + LEAKY)
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert "[F88Y3-32] warning" in result.stderr and "py.warnings" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_server_import_leaves_exactly_one_scrubbing_root_handler(tmp_path):
    # FastMCP's configure_logging installs a RichHandler (whose tracebacks
    # bypass formatters) if it runs first or with force=True.
    result = _run(
        """
        handlers = logging.getLogger().handlers
        print(len(handlers), type(handlers[0]).__name__,
              type(handlers[0].formatter).__name__)
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split() == ["1", "StreamHandler", "RedactingFormatter"]
