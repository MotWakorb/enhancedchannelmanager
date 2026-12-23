"""A crash, wherever it happens, reaches the container log scrubbed.

Bead enhancedchannelmanager-f88y3.31. ``exit_diagnostics`` installs
``sys.excepthook`` and ``threading.excepthook``. Each logged the crash through
the app's handlers, which scrub (f88y3.29), and then chained to Python's
default hook, which prints the raw traceback to ``sys.stderr``: the container
log. An exception whose text quoted a webhook URL or a bot token therefore
leaked it once in the clear, right under the scrubbed copy.
``sys.unraisablehook`` (an exception raised in ``__del__`` or a finalizer) was
never hooked, so Python's default printed those raw too.

These tests read stderr (``capsys`` / a real subprocess) and every app sink
(``_app_log_capture``). They also pin that the crash is still reported: the
type, the scrubbed message and the traceback stay, and the exit status of a
crashed process is unchanged.

The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import asyncio
import atexit
import logging
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path

import pytest

import exit_diagnostics as ed
from tests._app_log_capture import app_log_sinks  # noqa: F401 -- fixture

BACKEND_DIR = Path(__file__).resolve().parents[2]

# Telegram bot token, ``<id>:<30+ char run>``; the run is the secret.
BOT_SECRET = "Sy" * 9 + "Nt" * 9
BOT_URL = "https://api.telegram.org/bot" + "310031003:" + BOT_SECRET + "/sendMessage"
# Discord webhook URL: the last path segment is the token.
WEBHOOK_SECRET = "Hk" * 17 + "-" + "Wb" * 16
WEBHOOK_URL = "https://discord.com/api/webhooks/" + "3" * 18 + "/" + WEBHOOK_SECRET
# A provider URL with basic-auth userinfo.
USERINFO_SECRET = "Ba" * 6 + "31"
USERINFO_URL = "http://operator:" + USERINFO_SECRET + "@provider.example:8080/get.php"
# An API key in key=value form.
API_KEY_SECRET = "Ak" * 10 + "31"
API_KEY_PAIR = "api_key=" + API_KEY_SECRET

SECRETS = {
    "bot token": BOT_SECRET,
    "webhook token": WEBHOOK_SECRET,
    "basic-auth password": USERINFO_SECRET,
    "api key": API_KEY_SECRET,
}
LEAKY_TEXT = "bot=%s hook=%s src=%s %s" % (BOT_URL, WEBHOOK_URL, USERINFO_URL, API_KEY_PAIR)


def _leaked(text: str) -> list:
    return sorted(name for name, value in SECRETS.items() if value in text)


def _crash(marker: str) -> BaseException:
    try:
        raise ValueError("%s upstream failed: %s" % (marker, LEAKY_TEXT))
    except ValueError as error:
        return error


@pytest.fixture
def default_hooks():
    """Install the diagnostics over Python's DEFAULT hooks, as in production.

    main.py installs them at import time over whatever is set; pytest has its
    own threading and unraisable hooks in place, so a test sets the
    interpreter defaults first and restores everything after.
    """
    saved = (
        ed._installed,
        ed._prev_sys_excepthook,
        ed._prev_threading_excepthook,
        ed._prev_unraisablehook,
        sys.excepthook,
        threading.excepthook,
        sys.unraisablehook,
    )
    ed.uninstall()
    sys.excepthook = sys.__excepthook__
    threading.excepthook = threading.__excepthook__
    sys.unraisablehook = sys.__unraisablehook__
    ed.install()
    try:
        yield ed
    finally:
        atexit.unregister(ed.log_atexit)
        (
            ed._installed,
            ed._prev_sys_excepthook,
            ed._prev_threading_excepthook,
            ed._prev_unraisablehook,
            sys.excepthook,
            threading.excepthook,
            sys.unraisablehook,
        ) = saved
        if ed._installed:
            atexit.register(ed.log_atexit)


def _assert_reported_and_clean(app_log_sinks, stderr: str, marker: str) -> None:
    sinks = app_log_sinks.sinks()
    # Non-vacuous: the crash is in every sink, with its type and traceback.
    for name, text in sinks.items():
        assert marker in text, "crash not written to the %s sink" % name
        assert "ValueError" in text and "Traceback" in text, name
        assert _leaked(text) == [], "credentials leaked to the %s sink" % name
    assert _leaked(stderr) == [], "credentials printed raw to stderr"


# --- sys.excepthook ---------------------------------------------------------


def test_main_thread_crash_prints_nothing_raw_to_stderr(default_hooks, app_log_sinks, capsys):
    error = _crash("[F88Y3-31] main")

    sys.excepthook(type(error), error, error.__traceback__)

    _assert_reported_and_clean(app_log_sinks, capsys.readouterr().err, "[F88Y3-31] main")


def test_main_thread_crash_record_is_scrubbed_before_any_handler(default_hooks, caplog):
    # A handler-less logger, logging.lastResort and Handler.handleError all
    # print the record's own text, so the hook scrubs before it logs.
    error = _crash("[F88Y3-31] record")
    with caplog.at_level(logging.CRITICAL, logger="exit_diagnostics"):
        sys.excepthook(type(error), error, error.__traceback__)

    [record] = [r for r in caplog.records if "[F88Y3-31] record" in r.getMessage()]
    message = record.getMessage()
    assert _leaked(message) == []
    assert "[EXIT-DIAG]" in message and "ValueError" in message and "Traceback" in message
    assert record.exc_info is None


def test_main_thread_crash_still_chains_to_a_custom_hook(default_hooks):
    calls = []
    ed.uninstall()
    sys.excepthook = lambda *args: calls.append(args)
    ed.install()
    error = _crash("[F88Y3-31] custom")

    sys.excepthook(type(error), error, error.__traceback__)

    assert calls == [(type(error), error, error.__traceback__)]


# --- threading.excepthook ---------------------------------------------------


def test_thread_crash_prints_nothing_raw_to_stderr(default_hooks, app_log_sinks, capsys):
    error = _crash("[F88Y3-31] thread")
    args = types.SimpleNamespace(
        exc_type=type(error),
        exc_value=error,
        exc_traceback=error.__traceback__,
        thread=types.SimpleNamespace(name="worker-31"),
    )

    threading.excepthook(args)

    stderr = capsys.readouterr().err
    _assert_reported_and_clean(app_log_sinks, stderr, "[F88Y3-31] thread")
    assert "worker-31" in app_log_sinks.sinks()["console"]


def test_real_thread_crash_prints_nothing_raw_to_stderr(default_hooks, app_log_sinks, capsys):
    def crash():
        raise ValueError("[F88Y3-31] real thread " + LEAKY_TEXT)

    worker = threading.Thread(target=crash, name="real-worker-31")
    worker.start()
    worker.join()

    _assert_reported_and_clean(app_log_sinks, capsys.readouterr().err, "[F88Y3-31] real thread")


# --- sys.unraisablehook -----------------------------------------------------


def test_unraisable_exception_prints_nothing_raw_to_stderr(default_hooks, app_log_sinks, capsys):
    error = _crash("[F88Y3-31] unraisable")
    args = types.SimpleNamespace(
        exc_type=type(error),
        exc_value=error,
        exc_traceback=error.__traceback__,
        err_msg="Exception ignored in",
        object="<finalizer for " + WEBHOOK_URL + ">",
    )

    sys.unraisablehook(args)

    _assert_reported_and_clean(app_log_sinks, capsys.readouterr().err, "[F88Y3-31] unraisable")
    assert "Exception ignored in" in app_log_sinks.sinks()["console"]


def test_install_hooks_and_uninstall_restores_unraisablehook(default_hooks):
    assert sys.unraisablehook is ed._unraisablehook
    sentinel = lambda args: None  # noqa: E731
    ed.uninstall()
    sys.unraisablehook = sentinel
    ed.install()
    assert sys.unraisablehook is ed._unraisablehook
    ed.uninstall()
    assert sys.unraisablehook is sentinel


# --- asyncio loop handler: logs through the scrubbed handlers --------------


def test_loop_exception_is_scrubbed_in_every_sink_and_stderr(app_log_sinks, capsys, caplog):
    loop = asyncio.new_event_loop()
    try:
        ed.install_loop_handler(loop)
        error = _crash("[F88Y3-31] loop")
        with caplog.at_level(logging.CRITICAL, logger="exit_diagnostics"):
            loop.call_exception_handler({"message": "task failed", "exception": error})
    finally:
        loop.close()

    _assert_reported_and_clean(app_log_sinks, capsys.readouterr().err, "[F88Y3-31] loop")
    [record] = [r for r in caplog.records if "[F88Y3-31] loop" in r.getMessage()]
    assert _leaked(record.getMessage()) == []


# --- fail closed ------------------------------------------------------------


def test_scrubber_unavailable_withholds_the_text_and_keeps_the_type(
    default_hooks, monkeypatch, caplog
):
    monkeypatch.setitem(sys.modules, "log_utils", None)  # import fails
    error = _crash("[F88Y3-31] closed")
    with caplog.at_level(logging.CRITICAL, logger="exit_diagnostics"):
        sys.excepthook(type(error), error, error.__traceback__)

    message = "\n".join(r.getMessage() for r in caplog.records)
    assert "[EXIT-DIAG]" in message and "ValueError" in message
    assert "withheld" in message
    assert _leaked(message) == []


# --- the real interpreter crash path ----------------------------------------

_APP_LOGGING = textwrap.dedent(
    """
    import sys, threading
    sys.path.insert(0, {backend!r})
    import log_utils, observability
    log_utils.install_safe_logging()
    log_utils.install_ring_buffer()
    observability.install_json_logging()
    log_utils.install_log_redaction()
    import exit_diagnostics
    exit_diagnostics.install()
    LEAKY = {leaky!r}
    """
)


def _run_app_script(body: str, tmp_path: Path) -> subprocess.CompletedProcess:
    script = _APP_LOGGING.format(backend=str(BACKEND_DIR), leaky=LEAKY_TEXT) + textwrap.dedent(body)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_process_crash_keeps_exit_status_and_stderr_is_scrubbed(tmp_path):
    result = _run_app_script(
        """
        raise RuntimeError("[F88Y3-31] process " + LEAKY)
        """,
        tmp_path,
    )

    assert result.returncode == 1
    assert "[EXIT-DIAG] ECM process dying" in result.stderr
    assert "RuntimeError" in result.stderr and "[F88Y3-31] process" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_process_thread_crash_keeps_running_and_stderr_is_scrubbed(tmp_path):
    result = _run_app_script(
        """
        def crash():
            raise RuntimeError("[F88Y3-31] worker " + LEAKY)
        worker = threading.Thread(target=crash, name="worker-31")
        worker.start()
        worker.join()
        print("main thread still running")
        """,
        tmp_path,
    )

    assert result.returncode == 0
    assert "main thread still running" in result.stdout
    assert "Unhandled exception in thread 'worker-31'" in result.stderr
    assert "[F88Y3-31] worker" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


def test_process_unraisable_exception_is_scrubbed(tmp_path):
    result = _run_app_script(
        """
        import gc
        class Finalizer:
            def __del__(self):
                raise RuntimeError("[F88Y3-31] finalizer " + LEAKY)
        Finalizer()
        gc.collect()
        print("after finalizer")
        """,
        tmp_path,
    )

    assert result.returncode == 0
    assert "after finalizer" in result.stdout
    assert "[F88Y3-31] finalizer" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


# --- logging itself fails inside a hook (security review of 0252) ----------


class _RaisingFilter(logging.Filter):
    def filter(self, record):  # noqa: A003 - stdlib signature
        raise RuntimeError("filter broke")


@pytest.fixture
def raising_logger():
    target = logging.getLogger("exit_diagnostics")
    broken = _RaisingFilter()
    target.addFilter(broken)
    try:
        yield
    finally:
        target.removeFilter(broken)


def test_main_thread_hook_survives_a_failing_log_call(default_hooks, raising_logger, capfd):
    error = _crash("[F88Y3-31] broken log")

    sys.excepthook(type(error), error, error.__traceback__)  # must not raise

    err = capfd.readouterr().err
    assert "ValueError" in err and "[EXIT-DIAG]" in err
    assert _leaked(err) == []


def test_thread_hook_survives_a_failing_log_call(default_hooks, raising_logger, capfd):
    error = _crash("[F88Y3-31] broken thread log")
    args = types.SimpleNamespace(
        exc_type=type(error), exc_value=error, exc_traceback=error.__traceback__,
        thread=types.SimpleNamespace(name="worker-31"),
    )

    threading.excepthook(args)  # must not raise

    err = capfd.readouterr().err
    assert "ValueError" in err and "[EXIT-DIAG]" in err
    assert _leaked(err) == []


def test_thread_name_is_scrubbed(default_hooks, caplog):
    error = _crash("[F88Y3-31] named")
    args = types.SimpleNamespace(
        exc_type=type(error), exc_value=error, exc_traceback=error.__traceback__,
        thread=types.SimpleNamespace(name="poller " + WEBHOOK_URL),
    )
    with caplog.at_level(logging.CRITICAL, logger="exit_diagnostics"):
        threading.excepthook(args)

    [record] = [r for r in caplog.records if "[F88Y3-31] named" in r.getMessage()]
    assert _leaked(record.getMessage()) == []
    assert "poller" in record.getMessage()


def test_process_crash_with_a_failing_log_call_prints_no_raw_traceback(tmp_path):
    result = _run_app_script(
        """
        import logging
        class Broken(logging.Filter):
            def filter(self, record):
                raise RuntimeError("filter broke")
        logging.getLogger("exit_diagnostics").addFilter(Broken())
        raise ValueError("[F88Y3-31] broken process " + LEAKY)
        """,
        tmp_path,
    )

    assert result.returncode == 1
    assert "Error in sys.excepthook" not in result.stderr
    assert "ValueError" in result.stderr
    assert _leaked(result.stderr + result.stdout) == []


# --- warnings go through the scrubbed log (security review of 0252) --------


def test_app_warnings_are_logged_scrubbed_not_printed_raw(tmp_path):
    script = textwrap.dedent(
        """
        import sys, warnings
        sys.path.insert(0, {backend!r})
        import main
        warnings.warn("[F88Y3-31] warning " + {leaky!r})
        """
    ).format(backend=str(BACKEND_DIR), leaky=LEAKY_TEXT)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**__import__("os").environ, "CONFIG_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 0, result.stderr[-3000:]
    assert "[F88Y3-31] warning" in result.stderr
    assert "py.warnings" in result.stderr  # logged, not printed by warnings
    assert _leaked(result.stderr + result.stdout) == []
