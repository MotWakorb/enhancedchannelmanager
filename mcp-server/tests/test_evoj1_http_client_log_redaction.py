"""The MCP server's httpx and httpcore log lines name only a URL's origin.

Bead enhancedchannelmanager-evoj1. The MCP server talks to ECM through httpx,
whose logger writes ``HTTP Request: GET <url>`` at INFO, and the server's root
level is INFO. ``log_redaction`` copies the backend's record rewrite (pinned by
``backend/tests/unit/test_f88y3_32_mcp_log_redaction_parity.py``); these tests
check that the server installs it and that a real request line is rewritten.
The values are synthetic.
"""
import logging
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

import log_redaction

MCP_DIR = Path(__file__).resolve().parents[1]
ORIGIN_HOST = "evoj1-ecm.example"
SECRET = "evoj1mcpQ7wz"
URL = f"http://{ORIGIN_HOST}:6100/api/channels/{SECRET}?search={SECRET}"
URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")


@pytest.fixture
def httpx_logger_with_filter():
    logger = logging.getLogger("httpx")
    saved = (logger.level, list(logger.filters))
    logger.setLevel(logging.INFO)
    log_redaction.install_http_client_log_redaction()
    yield
    logger.setLevel(saved[0])
    logger.filters[:] = saved[1]


def test_a_request_line_names_only_the_origin(httpx_logger_with_filter, caplog):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    with caplog.at_level(logging.INFO, logger="httpx"):
        with httpx.Client(transport=transport) as client:
            client.get(URL)

    [message] = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    [url] = URL_IN_TEXT_RE.findall(message)
    parts = urlsplit(url)
    assert (parts.hostname, parts.port, parts.path, parts.query) == (ORIGIN_HOST, 6100, "", "")
    assert SECRET not in message


def test_the_server_installs_the_filter(tmp_path):
    script = textwrap.dedent(
        """
        import logging, server, log_redaction
        names = log_redaction.HTTP_CLIENT_LOGGER_NAMES
        ok = [
            any(isinstance(f, log_redaction.HttpClientLogRedactionFilter)
                for f in logging.getLogger(name).filters)
            for name in names
        ]
        print("installed=%d/%d" % (sum(ok), len(names)))
        """
    )
    env = dict(os.environ, MCP_SECRETS_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=MCP_DIR, env=env, capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    count = len(log_redaction.HTTP_CLIENT_LOGGER_NAMES)
    assert result.stdout.strip().splitlines()[-1] == f"installed={count}/{count}"
