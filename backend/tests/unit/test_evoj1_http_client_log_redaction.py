"""httpx and httpcore log lines never quote a full URL, whatever their level.

Bead ``enhancedchannelmanager-evoj1``. httpx logs ``HTTP Request: GET <url>``
at INFO with the whole URL, which for an Xtream Codes provider carries the
account in the path or the query. ``main`` pins the ``httpx`` logger at
WARNING, so the line is not written today, but a level change (a test run, a
debugging session, a library default) would put credentials in every sink
that does not scrub, ``caplog`` and a handler added later among them.

A filter on the ``httpx`` and ``httpcore`` loggers now rewrites each record
before any handler sees it: every URL becomes its origin, and the text then
goes through the log scrubber. The values are synthetic (docs/pytest_conventions.md).
"""
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

import log_utils
from log_utils import HTTP_CLIENT_LOGGER_NAMES, HttpClientLogRedactionFilter, install_http_client_log_redaction

USER = "evoj1user42"
PASSWORD = "evoj1pw9Kq"
TOKEN = "evoj1tok7Zr"
ORIGIN_HOST = "evoj1-provider.example"
XC_URL = f"http://{ORIGIN_HOST}:8080/live/{USER}/{PASSWORD}/13365.ts?token={TOKEN}"
QUERY_URL = f"http://{ORIGIN_HOST}:8080/player_api.php?username={USER}&password={PASSWORD}"
URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")


@pytest.fixture
def http_client_loggers():
    """INFO on httpx and DEBUG on httpcore, with the filter installed; restored after."""
    saved = {}
    for name in HTTP_CLIENT_LOGGER_NAMES:
        logger = logging.getLogger(name)
        saved[name] = (logger.level, list(logger.filters))
        for log_filter in list(logger.filters):
            if isinstance(log_filter, HttpClientLogRedactionFilter):
                logger.removeFilter(log_filter)
    logging.getLogger("httpx").setLevel(logging.INFO)
    logging.getLogger("httpcore").setLevel(logging.DEBUG)
    install_http_client_log_redaction()
    yield
    for name, (level, filters) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.filters[:] = filters


async def _request(url):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get(url)
    assert response.status_code == 200


def _httpx_messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == "httpx"]


def _assert_origin_only(message):
    urls = URL_IN_TEXT_RE.findall(message)
    assert len(urls) == 1, message
    parts = urlsplit(urls[0])
    assert (parts.hostname, parts.port, parts.path, parts.query) == (ORIGIN_HOST, 8080, "", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [XC_URL, QUERY_URL], ids=["xc-path", "xc-query"])
async def test_an_info_request_line_names_only_the_origin(http_client_loggers, caplog, url):
    with caplog.at_level(logging.INFO, logger="httpx"):
        await _request(url)

    [message] = _httpx_messages(caplog)
    assert message.startswith("HTTP Request: GET ")
    _assert_origin_only(message)
    for secret in (USER, PASSWORD, TOKEN):
        assert secret not in message


def test_the_filter_rewrites_the_record_for_every_handler(http_client_loggers):
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "HTTP Request: %s %s \"%s %d %s\"",
        ("GET", httpx.URL(XC_URL), "HTTP/1.1", 200, "OK"), None,
    )

    assert HttpClientLogRedactionFilter().filter(record) is True
    assert record.args == ()
    _assert_origin_only(record.getMessage())
    assert PASSWORD not in record.getMessage()


def test_a_registered_value_outside_a_url_is_still_scrubbed(http_client_loggers):
    log_utils._reset_sensitive_values_for_tests()
    try:
        log_utils.register_sensitive_values(PASSWORD)
        record = logging.LogRecord(
            "httpcore.connection", logging.DEBUG, __file__, 1, "trace %s", (f"pw {PASSWORD}",), None,
        )
        HttpClientLogRedactionFilter().filter(record)
    finally:
        log_utils._reset_sensitive_values_for_tests()
    assert record.getMessage() == "trace pw ***REDACTED***"


def test_a_record_that_cannot_be_formatted_is_withheld():
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, "%s %s", (XC_URL,), None)

    assert HttpClientLogRedactionFilter().filter(record) is True
    assert record.getMessage() == "[log message withheld: format failed]"


def test_install_is_idempotent(http_client_loggers):
    install_http_client_log_redaction()
    for name in HTTP_CLIENT_LOGGER_NAMES:
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, HttpClientLogRedactionFilter) for f in filters) == 1, name


# ---------------------------------------------------------------------------
# The whole httpx/httpcore hierarchy, not a list of names (bead 8wpwe)
# ---------------------------------------------------------------------------

# Synthetic names standing in for a child logger a later httpcore adds. A
# logger's filters do not apply to its children's records, so a name the
# install list does not know about must still be covered.
FUTURE_CHILD = "httpcore.evoj1_future_child"
EXISTING_CHILD = "httpcore._evoj1_existing.child"


@pytest.fixture
def isolated_http_client_logging():
    """The app's record factory and the filter on every httpx/httpcore logger; restored after."""
    saved_factory = logging.getLogRecordFactory()
    manager = logging.Logger.manager
    saved = {}
    for name in list(manager.loggerDict) + list(HTTP_CLIENT_LOGGER_NAMES):
        logger = logging.getLogger(name)
        saved[name] = (logger.level, list(logger.filters))
    try:
        log_utils.install_safe_logging()
        yield
    finally:
        logging.setLogRecordFactory(saved_factory)
        for name, (level, filters) in saved.items():
            logger = logging.getLogger(name)
            logger.setLevel(level)
            logger.filters[:] = filters
        for name in (FUTURE_CHILD, EXISTING_CHILD):
            if name not in saved:
                manager.loggerDict.pop(name, None)


def _has_redaction_filter(name):
    return any(isinstance(f, HttpClientLogRedactionFilter) for f in logging.getLogger(name).filters)


def test_install_covers_every_existing_descendant_by_prefix(isolated_http_client_logging):
    logging.getLogger(EXISTING_CHILD)
    logging.getLogger("httpcorex.unrelated")
    install_http_client_log_redaction()

    assert _has_redaction_filter(EXISTING_CHILD)
    assert _has_redaction_filter("httpcore._evoj1_existing")
    assert not _has_redaction_filter("httpcorex.unrelated")


@pytest.mark.parametrize("url", [XC_URL, QUERY_URL], ids=["xc-path", "xc-query"])
def test_a_child_logger_created_after_install_is_redacted(
    isolated_http_client_logging, caplog, url
):
    install_http_client_log_redaction()
    assert FUTURE_CHILD not in logging.Logger.manager.loggerDict
    child = logging.getLogger(FUTURE_CHILD)
    child.setLevel(logging.DEBUG)
    assert not child.filters

    with caplog.at_level(logging.DEBUG, logger=FUTURE_CHILD):
        child.debug("send_request_headers.started request=<Request [b'GET' %s]>", url)

    [message] = [r.getMessage() for r in caplog.records if r.name == FUTURE_CHILD]
    _assert_origin_only(message)
    for secret in (USER, PASSWORD, TOKEN):
        assert secret not in message


def test_records_outside_the_http_client_hierarchy_are_untouched(
    isolated_http_client_logging, caplog
):
    install_http_client_log_redaction()
    with caplog.at_level(logging.INFO, logger="httpcorex"):
        logging.getLogger("httpcorex").info("fetch %s", XC_URL)
    [record] = [r for r in caplog.records if r.name == "httpcorex"]
    assert record.getMessage() == f"fetch {XC_URL}"


_APP_STARTUP_PROBE = """
import json, logging, sys
import main  # the app's real logging setup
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


def test_the_app_redacts_a_child_logger_created_after_startup():
    """A fresh interpreter: the app's startup alone covers a logger it never named."""
    result = subprocess.run(
        [sys.executable, "-c", _APP_STARTUP_PROBE, FUTURE_CHILD, XC_URL],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    [line] = [l for l in result.stdout.splitlines() if l.startswith("PROBE=")]
    [message] = json.loads(line.removeprefix("PROBE="))
    _assert_origin_only(message)
    for secret in (USER, PASSWORD, TOKEN):
        assert secret not in message


def test_the_app_installs_the_filter_at_startup():
    import main  # noqa: F401 - importing the app runs its logging setup

    for name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
        assert any(
            isinstance(f, HttpClientLogRedactionFilter) for f in logging.getLogger(name).filters
        ), name
