"""Every log sink scrubs credentials, whatever the call site logs.

Bead enhancedchannelmanager-f88y3.29. The app writes each record to three
sinks: the console JSON handler (the container log), the in-memory ring
buffer (debug bundles) and the persistent ``ecm.log``. Only ``ecm.log`` used
to scrub, so any call site that logged raw text holding a webhook URL, a bot
token or a password leaked it to ``docker logs`` and to the ring buffer.
These tests log the secrets RAW from an arbitrary logger, the way a careless
call site would, and read every sink the app installs (``_app_log_capture``):
the plain message, ``%``-args, ``exc_info`` tracebacks, a chained exception,
a format error, and uvicorn's own handlers, which do not propagate to root.

The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import io
import json
import logging
import logging.config
from pathlib import Path

import pytest

import log_utils
from tests._app_log_capture import app_log_sinks  # noqa: F401 -- fixture

LOGGER_NAME = "f88y3_29.arbitrary_call_site"
# Telegram bot token shape: ``<id>:<35+ char run>``. The run is the secret.
BOT_SECRET = "Fk" * 9 + "Zx" * 9
BOT_TOKEN = "100029029:" + BOT_SECRET
BOT_URL = "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage"
# Discord webhook URL: the last path segment is the token.
WEBHOOK_SECRET = "Qw" * 17 + "-" + "Er" * 16
WEBHOOK_URL = "https://discord.com/api/webhooks/" + "2" * 18 + "/" + WEBHOOK_SECRET
PASSWORD_SECRET = "Pz" * 6 + "29"
PASSWORD_PAIR = "password=" + PASSWORD_SECRET

SECRETS = {
    "bot token": BOT_SECRET,
    "webhook token": WEBHOOK_SECRET,
    "password": PASSWORD_SECRET,
}
LEAKY_TEXT = "url=%s hook=%s login %s" % (BOT_URL, WEBHOOK_URL, PASSWORD_PAIR)


def _leaks(sinks: dict) -> dict:
    return {
        sink: sorted(name for name, value in SECRETS.items() if value in text)
        for sink, text in sinks.items()
        if any(value in text for value in SECRETS.values())
    }


def _assert_logged_and_clean(sinks: dict, marker: str) -> None:
    # Non-vacuous: the record reached every sink.
    missing = [sink for sink, text in sinks.items() if marker not in text]
    assert missing == [], "record not written to these sinks"
    assert _leaks(sinks) == {}, "credentials leaked to these sinks"


def test_plain_message_secrets_are_absent_from_every_sink(app_log_sinks):
    logging.getLogger(LOGGER_NAME).warning("[F88Y3-29] plain " + LEAKY_TEXT)

    _assert_logged_and_clean(app_log_sinks.sinks(), "[F88Y3-29] plain")


def test_percent_args_secrets_are_absent_from_every_sink(app_log_sinks):
    logging.getLogger(LOGGER_NAME).warning(
        "[F88Y3-29] args url=%s hook=%s login %s", BOT_URL, WEBHOOK_URL, PASSWORD_PAIR,
    )

    _assert_logged_and_clean(app_log_sinks.sinks(), "[F88Y3-29] args")


def test_exc_info_traceback_secrets_are_absent_from_every_sink(app_log_sinks):
    try:
        raise RuntimeError("upstream failed: " + LEAKY_TEXT)
    except RuntimeError:
        logging.getLogger(LOGGER_NAME).exception("[F88Y3-29] exc_info")

    sinks = app_log_sinks.sinks()
    _assert_logged_and_clean(sinks, "[F88Y3-29] exc_info")
    # The traceback itself is still there.
    assert all("RuntimeError" in text for text in sinks.values())


def test_chained_exception_secrets_are_absent_from_every_sink(app_log_sinks):
    try:
        try:
            raise ConnectionError("cause " + LEAKY_TEXT)
        except ConnectionError as inner:
            raise ValueError("wrapper hook " + WEBHOOK_URL) from inner
    except ValueError:
        logging.getLogger(LOGGER_NAME).error("[F88Y3-29] chained", exc_info=True)

    sinks = app_log_sinks.sinks()
    _assert_logged_and_clean(sinks, "[F88Y3-29] chained")
    assert all("ConnectionError" in text and "ValueError" in text for text in sinks.values())


def test_stack_info_record_is_emitted_and_clean(app_log_sinks):
    logging.getLogger(LOGGER_NAME).warning(
        "[F88Y3-29] stack %s", BOT_URL, stack_info=True,
    )

    sinks = app_log_sinks.sinks()
    _assert_logged_and_clean(sinks, "[F88Y3-29] stack")
    assert all("Stack (most recent call last)" in text for text in sinks.values())


def test_bare_bot_token_is_absent_from_every_sink(app_log_sinks):
    """A token quoted bare, outside any Bot API URL (``id:secret``)."""
    logging.getLogger(LOGGER_NAME).warning("[F88Y3-29] bare token %s", BOT_TOKEN)

    _assert_logged_and_clean(app_log_sinks.sinks(), "[F88Y3-29] bare token")


def test_normal_message_is_unchanged(app_log_sinks):
    message = "[CHANNELS] Created channel id=42 name=ESPN HD (sports) in 12.3ms"
    logging.getLogger(LOGGER_NAME).info("[CHANNELS] Created channel id=%s name=%s in %.1fms",
                                        42, "ESPN HD (sports)", 12.34)

    sinks = app_log_sinks.sinks()
    console_records = [json.loads(line) for line in sinks["console"].splitlines() if line]
    assert [record["msg"] for record in console_records] == [message]
    assert set(console_records[0]) >= {"ts", "level", "logger", "msg", "trace_id"}
    assert sinks["ring_buffer"].endswith(" - %s - INFO - %s" % (LOGGER_NAME, message))
    assert "***REDACTED***" not in "".join(sinks.values())


def test_a_failing_scrubber_still_emits_the_record_without_the_secret(
    app_log_sinks, monkeypatch,
):
    def explode(*_args, **_kwargs):
        raise RuntimeError("scrubber broke")

    monkeypatch.setattr(log_utils, "_redact_persistent_string", explode)
    logging.getLogger(LOGGER_NAME).warning("[F88Y3-29] broken scrubber " + LEAKY_TEXT)

    sinks = app_log_sinks.sinks()
    # The record still produces a line naming its logger and level.
    for sink in ("console", "ring_buffer"):
        assert LOGGER_NAME in sinks[sink], sink
        assert "WARNING" in sinks[sink], sink
    # ecm.log keeps its own fail-closed marker.
    assert "scrub_failed" in sinks["persistent"]
    assert _leaks(sinks) == {}


def test_a_format_error_does_not_print_the_raw_arguments(app_log_sinks, capsys):
    """A call with too few ``%`` placeholders makes formatting raise.

    The stdlib ``Handler.handleError`` then prints the raw message and
    arguments to stderr, which is the container log. The record is routed
    to the app's console and ring handlers only (pytest's own capture
    handler fails the test on a format error by design).
    """
    root = logging.getLogger()
    isolated = logging.getLogger(LOGGER_NAME + ".format_error")
    isolated.propagate = False
    app_handlers = [
        handler for handler in root.handlers
        if handler is log_utils._ring_handler
        or getattr(handler, "_ecm_json_handler", False)
    ]
    assert len(app_handlers) == 2
    for handler in app_handlers:
        isolated.addHandler(handler)
    try:
        isolated.warning("[F88Y3-29] format error %s", BOT_URL, WEBHOOK_URL)
    finally:
        for handler in app_handlers:
            isolated.removeHandler(handler)
        isolated.propagate = True

    stderr = capsys.readouterr().err
    sinks = app_log_sinks.sinks()
    sinks = {"stderr": stderr, "console": sinks["console"], "ring_buffer": sinks["ring_buffer"]}
    assert _leaks(sinks) == {}
    assert LOGGER_NAME + ".format_error" in sinks["console"]
    assert LOGGER_NAME + ".format_error" in sinks["ring_buffer"]


@pytest.fixture
def uvicorn_log_streams():
    """Install uvicorn's own logging config, as ``uvicorn main:app`` does
    before importing the app, with its streams captured."""
    uvicorn_config = pytest.importorskip("uvicorn.config")
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
            logging.getLogger(name).disabled,
        )
        for name in names
    }
    logging.config.dictConfig(uvicorn_config.LOGGING_CONFIG)
    streams = {}
    for name in ("uvicorn", "uvicorn.access"):
        stream = io.StringIO()
        for handler in logging.getLogger(name).handlers:
            handler.setStream(stream)
        streams[name] = stream
    try:
        yield streams
    finally:
        for name, (handlers, level, propagate, disabled) in saved.items():
            logger = logging.getLogger(name)
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
            for handler in handlers:
                logger.addHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate
            logger.disabled = disabled


def test_uvicorn_error_and_access_handlers_scrub(uvicorn_log_streams):
    log_utils.install_log_redaction()

    try:
        raise RuntimeError("ASGI app failed " + LEAKY_TEXT)
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    # uvicorn's access line format and argument order.
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:50000", "GET", "/api/hook?url=" + WEBHOOK_URL + "&" + PASSWORD_PAIR,
        "1.1", 200,
    )

    sinks = {name: stream.getvalue() for name, stream in uvicorn_log_streams.items()}
    assert "Exception in ASGI application" in sinks["uvicorn"]
    assert "RuntimeError" in sinks["uvicorn"]
    assert '"GET /api/hook?url=' in sinks["uvicorn.access"]
    assert _leaks(sinks) == {}


def test_install_log_redaction_is_idempotent(uvicorn_log_streams):
    log_utils.install_log_redaction()
    log_utils.install_log_redaction()

    for name in ("uvicorn", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            formatter = handler.formatter
            assert isinstance(formatter, log_utils.RedactingFormatter)
            assert not isinstance(formatter.inner, log_utils.RedactingFormatter)


def test_main_installs_redaction_after_its_handlers():
    """main.py wraps the handlers present at import (uvicorn's included)."""
    source = (Path(__file__).resolve().parents[2] / "main.py").read_text()
    observability_at = source.index("install_observability(level=")
    redaction_at = source.index("install_log_redaction()")
    assert observability_at < redaction_at


async def test_debug_bundle_ring_fallback_is_clean_and_readable(app_log_sinks, test_engine):
    """The bundle re-scrubs ring lines that are already scrubbed; the result
    must stay clean and legible, not a mangled double redaction."""
    from tests.routers.test_d0hoc_debug_bundle_credential_leak import (
        build_bundle,
        extract_members,
    )

    logger = logging.getLogger(LOGGER_NAME)
    logger.warning("[F88Y3-29] bundle %s", LEAKY_TEXT)
    logger.info("[F88Y3-29] bundle normal line channel=ESPN HD")
    ring = log_utils.get_ring_buffer_snapshot()
    assert any("[F88Y3-29] bundle normal line" in line for line in ring.lines)

    payload = await build_bundle(
        test_engine,
        persistent_log_snapshot=log_utils.PersistentLogSnapshot(
            files=(), incomplete=False, reason=None, handler_degraded=True,
            rotation_saturated=False, byte_limit_reached=False,
        ),
        ring_log_snapshot=ring,
    )
    logs = extract_members(payload)["logs.txt"].decode()

    assert _leaks({"bundle": logs}) == {}
    assert "[F88Y3-29] bundle normal line channel=ESPN HD" in logs
    assert "bot***REDACTED***/sendMessage" in logs
    assert "REDACTED***REDACTED" not in logs
    assert "******" not in logs
