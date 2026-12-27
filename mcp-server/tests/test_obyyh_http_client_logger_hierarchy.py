"""The MCP server redacts every httpx and httpcore logger, not a list of names.

Bead enhancedchannelmanager-obyyh, the MCP side of backend bead 8wpwe. The
evoj1 filter sits on httpx, httpcore and five httpcore 1.x child loggers named
in ``HTTP_CLIENT_LOGGER_NAMES``. A logger's filters do not apply to its
children's records, so a child logger a later httpcore adds would write whole
URLs, credentials included, to any handler that does not scrub.

Coverage now goes by hierarchy, as in the backend: installing the filter also
covers every logger that already exists under ``httpx`` or ``httpcore``, and
the server's logging setup hooks the record factory so a child created later
is rewritten without being named. The logger names below are synthetic
stand-ins for such children, and the values are synthetic too.
"""
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import log_redaction

MCP_DIR = Path(__file__).resolve().parents[1]
USER = "obyyhuser42"
PASSWORD = "obyyhpw9Kq"
TOKEN = "obyyhtok7Zr"
ORIGIN_HOST = "obyyh-provider.example"
XC_URL = f"http://{ORIGIN_HOST}:8080/live/{USER}/{PASSWORD}/13365.ts?token={TOKEN}"
QUERY_URL = f"http://{ORIGIN_HOST}:8080/player_api.php?username={USER}&password={PASSWORD}"
URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")

FUTURE_CHILD = "httpcore.obyyh_future_child"
EXISTING_CHILD = "httpcore._obyyh_existing.child"
UNRELATED = "httpcorex.obyyh_unrelated"


def _assert_origin_only(message):
    [url] = URL_IN_TEXT_RE.findall(message)
    parts = urlsplit(url)
    assert (parts.hostname, parts.port, parts.path, parts.query) == (ORIGIN_HOST, 8080, "", "")
    for secret in (USER, PASSWORD, TOKEN):
        assert secret not in message


def _has_redaction_filter(name):
    return any(
        isinstance(f, log_redaction.HttpClientLogRedactionFilter)
        for f in logging.getLogger(name).filters
    )


@pytest.fixture
def bare_logging():
    """A plain record factory and no redaction filter on any httpx/httpcore
    logger, so each test installs what it checks; everything restored after."""
    manager = logging.Logger.manager
    saved_factory = logging.getLogRecordFactory()
    saved = {}
    for name in list(manager.loggerDict) + list(log_redaction.HTTP_CLIENT_LOGGER_NAMES):
        logger = logging.getLogger(name)
        saved[name] = (logger.level, list(logger.filters))
        if log_redaction.is_http_client_logger(name):
            logger.filters[:] = [
                f for f in logger.filters
                if not isinstance(f, log_redaction.HttpClientLogRedactionFilter)
            ]
    logging.setLogRecordFactory(logging.LogRecord)
    try:
        yield
    finally:
        logging.setLogRecordFactory(saved_factory)
        for name, (level, filters) in saved.items():
            logger = logging.getLogger(name)
            logger.setLevel(level)
            logger.filters[:] = filters
        for name in (FUTURE_CHILD, EXISTING_CHILD, "httpcore._obyyh_existing", UNRELATED):
            if name not in saved:
                manager.loggerDict.pop(name, None)


def test_hierarchy_membership_is_by_dotted_prefix():
    for name in ("httpx", "httpcore", "httpcore.http11", FUTURE_CHILD, "httpx._client"):
        assert log_redaction.is_http_client_logger(name), name
    for name in ("httpcorex", UNRELATED, "httpx2", "mcp.httpx", ""):
        assert not log_redaction.is_http_client_logger(name), name


def test_install_covers_every_existing_descendant(bare_logging):
    logging.getLogger(EXISTING_CHILD)
    logging.getLogger(UNRELATED)
    log_redaction.install_http_client_log_redaction()

    assert _has_redaction_filter(EXISTING_CHILD)
    assert _has_redaction_filter("httpcore._obyyh_existing")
    assert not _has_redaction_filter(UNRELATED)


def test_a_child_created_before_install_is_redacted(bare_logging, caplog):
    child = logging.getLogger(EXISTING_CHILD)
    child.setLevel(logging.DEBUG)
    log_redaction.install_http_client_log_redaction()

    with caplog.at_level(logging.DEBUG, logger=EXISTING_CHILD):
        child.debug("send_request_headers.started request=<Request [b'GET' %s]>", XC_URL)

    [message] = [r.getMessage() for r in caplog.records if r.name == EXISTING_CHILD]
    _assert_origin_only(message)


@pytest.mark.parametrize("url", [XC_URL, QUERY_URL], ids=["xc-path", "xc-query"])
def test_a_child_created_after_install_is_redacted(bare_logging, caplog, url):
    log_redaction.install_http_client_log_redaction()
    log_redaction.install_http_client_record_factory()
    assert FUTURE_CHILD not in logging.Logger.manager.loggerDict
    child = logging.getLogger(FUTURE_CHILD)
    child.setLevel(logging.DEBUG)
    assert not child.filters

    with caplog.at_level(logging.DEBUG, logger=FUTURE_CHILD):
        child.debug("send_request_headers.started request=<Request [b'GET' %s]>", url)

    [message] = [r.getMessage() for r in caplog.records if r.name == FUTURE_CHILD]
    _assert_origin_only(message)


def test_records_outside_the_hierarchy_are_untouched(bare_logging, caplog):
    log_redaction.install_http_client_log_redaction()
    log_redaction.install_http_client_record_factory()
    with caplog.at_level(logging.INFO, logger=UNRELATED):
        logging.getLogger(UNRELATED).info("fetch %s", XC_URL)
    [record] = [r for r in caplog.records if r.name == UNRELATED]
    assert record.getMessage() == f"fetch {XC_URL}"


def test_the_factory_hook_keeps_the_previous_factory_and_installs_once(bare_logging):
    seen = []

    def previous(*args, **kwargs):
        record = logging.LogRecord(*args, **kwargs)
        seen.append(record.name)
        return record

    logging.setLogRecordFactory(previous)
    log_redaction.install_http_client_record_factory()
    hooked = logging.getLogRecordFactory()
    log_redaction.install_http_client_record_factory()
    assert logging.getLogRecordFactory() is hooked

    record = hooked(FUTURE_CHILD, logging.INFO, __file__, 1, "GET %s", (XC_URL,), None)
    assert seen == [FUTURE_CHILD]
    _assert_origin_only(record.getMessage())


def test_a_record_that_cannot_be_formatted_is_withheld_not_raised(bare_logging):
    log_redaction.install_http_client_record_factory()
    factory = logging.getLogRecordFactory()
    record = factory(FUTURE_CHILD, logging.INFO, __file__, 1, "%d %s", ("not-a-number",), None)
    assert record.getMessage() == "[log message withheld: format failed]"


_SERVER_STARTUP_PROBE = """
import json, logging, sys
import server  # the server's real logging setup
seen = []
class Collect(logging.Handler):
    def emit(self, record):
        seen.append(record.getMessage())
child = logging.getLogger(sys.argv[1])
child.setLevel(logging.DEBUG)
child.addHandler(Collect())
child.propagate = False
child.debug("connect_tcp.started url=%s", sys.argv[2])
print("PROBE=" + json.dumps(seen))
"""


def test_the_server_redacts_a_child_logger_created_after_startup(tmp_path):
    """A fresh interpreter: the server's startup alone covers a logger it never
    named, writing to a handler that does not scrub."""
    env = dict(os.environ, MCP_SECRETS_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-c", _SERVER_STARTUP_PROBE, FUTURE_CHILD, XC_URL],
        cwd=MCP_DIR, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    [line] = [l for l in result.stdout.splitlines() if l.startswith("PROBE=")]
    [message] = json.loads(line.removeprefix("PROBE="))
    _assert_origin_only(message)
