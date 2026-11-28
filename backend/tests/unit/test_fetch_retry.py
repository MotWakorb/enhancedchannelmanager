"""Shared transport-only retry policy for pinned build-input fetches.

enhancedchannelmanager-3t6n3: one helper (``build_native_runtime.retry_transport``)
retries transport interruptions only. Identity decisions (HTTP 4xx, TLS
certificate/handshake failures, hash/size mismatches) are never retried.
"""

from __future__ import annotations

import errno
import importlib.util
import socket
import ssl
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

ROOT = Path(__file__).resolve().parents[3]
URL = "https://ftp.gnu.org/gnu/binutils/binutils-2.44.tar.gz"


@pytest.fixture
def builder():
    spec = importlib.util.spec_from_file_location(
        "build_native_runtime", ROOT / "scripts/build_native_runtime.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def no_wait(monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    return waits


def _plain_oserror(code: int) -> OSError:
    # OSError(errno, ...) maps some codes to subclasses; ENETUNREACH and
    # EHOSTUNREACH stay plain OSError, which is exactly the shape that urllib
    # wrapped in URLError on the failing 3t6n3 run.
    return OSError(code, "recorded transport failure")


def _tls_error(reason: str) -> ssl.SSLError:
    error = ssl.SSLError(ssl.SSL_ERROR_SSL, f"[SSL: {reason}] recorded ({reason})")
    error.reason = reason
    return error


TRANSIENT_ERRNOS = [
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.ETIMEDOUT,
    errno.ECONNRESET,
    errno.ECONNREFUSED,
]

# HTTPError is itself a URLError, so HTTP statuses are never wrapped; the
# transport lists below are also checked inside URLError.reason.
TRANSIENT_HTTP = [
    pytest.param(HTTPError(URL, code, "transient", {}, None), id=f"http-{code}")
    for code in [429, 500, 502, 503, 504]
]

TRANSIENT_TRANSPORT = [
    pytest.param(ConnectionResetError("reset"), id="connection-reset"),
    pytest.param(ConnectionRefusedError("refused"), id="connection-refused"),
    pytest.param(ConnectionAbortedError("aborted"), id="connection-aborted"),
    pytest.param(TimeoutError("timed out"), id="timeout"),
    pytest.param(socket.timeout("timed out"), id="socket-timeout"),
    *[
        pytest.param(_plain_oserror(code), id=f"errno-{errno.errorcode[code]}")
        for code in TRANSIENT_ERRNOS
    ],
    pytest.param(
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        id="gaierror-eai-again",
    ),
    pytest.param(
        ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "EOF occurred in violation of protocol"),
        id="ssl-eof",
    ),
    pytest.param(_tls_error("UNEXPECTED_EOF_WHILE_READING"), id="ssl-unexpected-eof"),
    pytest.param(IncompleteRead(b"partial", 100), id="incomplete-read"),
    pytest.param(
        RemoteDisconnected("Remote end closed connection without response"),
        id="remote-disconnected",
    ),
]

FATAL_HTTP = [
    pytest.param(HTTPError(URL, code, "permanent", {}, None), id=f"http-{code}")
    for code in [400, 401, 403, 404, 410, 501, 505]
]

FATAL_OTHER = [
    pytest.param(
        ssl.SSLCertVerificationError(
            1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
        ),
        id="ssl-cert-verify",
    ),
    pytest.param(_tls_error("WRONG_VERSION_NUMBER"), id="ssl-wrong-version"),
    pytest.param(_tls_error("SSLV3_ALERT_HANDSHAKE_FAILURE"), id="ssl-handshake"),
    pytest.param(
        ssl.SSLError(ssl.SSL_ERROR_SSL, "other TLS handshake failure"), id="ssl-other"
    ),
    pytest.param(
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        id="gaierror-noname",
    ),
    pytest.param(OSError(errno.ENOENT, "missing"), id="errno-ENOENT"),
    pytest.param(OSError("no errno"), id="oserror-no-errno"),
    pytest.param(PermissionError("local permissions"), id="permission"),
    pytest.param(FileExistsError("destination exists"), id="file-exists"),
    pytest.param(BrokenPipeError("broken pipe"), id="broken-pipe-not-listed"),
    pytest.param(ValueError("sha256 mismatch"), id="value-error"),
    pytest.param(RuntimeError("size mismatch"), id="runtime-error"),
]


@pytest.mark.parametrize("error", [*TRANSIENT_HTTP, *TRANSIENT_TRANSPORT])
def test_transport_interruptions_are_transient(builder, error):
    assert builder.is_transient_fetch_error(error) is True


@pytest.mark.parametrize("error", TRANSIENT_TRANSPORT)
def test_transport_interruptions_wrapped_in_urlerror_are_transient(builder, error):
    assert builder.is_transient_fetch_error(URLError(error)) is True


@pytest.mark.parametrize("error", [*FATAL_HTTP, *FATAL_OTHER])
def test_identity_and_permanent_failures_are_fatal(builder, error):
    assert builder.is_transient_fetch_error(error) is False


@pytest.mark.parametrize("error", FATAL_OTHER)
def test_identity_and_permanent_failures_wrapped_in_urlerror_are_fatal(
    builder, error
):
    assert builder.is_transient_fetch_error(URLError(error)) is False


def test_recorded_3t6n3_network_unreachable_shape_is_transient(builder):
    # Exact shape from PR runs 45837891277 / 45850079600: urllib raised
    # "<urlopen error [Errno 101] Network unreachable>".
    error = URLError(OSError(101, "Network unreachable"))
    assert str(error) == "<urlopen error [Errno 101] Network unreachable>"
    assert builder.is_transient_fetch_error(error) is True


def test_string_reason_urlerror_is_fatal(builder):
    assert builder.is_transient_fetch_error(URLError("unknown url type: ftp")) is False


def test_caller_integrity_errors_are_fatal(builder, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from alpine_source_inputs import InputError
    from verify_musllinux_gnu import AttributionError

    for error in [
        builder.BuildError("source/RPM checksum mismatch"),
        InputError("original Python input hash/size mismatch"),
        AttributionError("downloaded whole-wheel identity mismatch"),
    ]:
        assert builder.is_transient_fetch_error(error) is False


def test_transient_then_success_retries_once_with_backoff(builder, no_wait, capsys):
    calls, retried = [], []

    def operation(attempt):
        calls.append(attempt)
        if attempt == 1:
            raise URLError(_plain_oserror(errno.ENETUNREACH))
        return "bytes"

    result = builder.retry_transport(
        operation, label=URL, on_retry=lambda attempt, exc: retried.append(attempt)
    )
    assert result == "bytes"
    assert calls == [1, 2] and retried == [1] and no_wait == [1.0]
    out = capsys.readouterr().out
    assert URL in out and "1/3" in out


def test_fatal_error_is_raised_unchanged_with_no_wait_or_reset(builder, no_wait):
    calls, retried = [], []
    error = HTTPError(URL, 404, "missing", {}, None)

    def operation(attempt):
        calls.append(attempt)
        raise error

    with pytest.raises(HTTPError) as failure:
        builder.retry_transport(
            operation, label=URL, on_retry=lambda *_a: retried.append(1)
        )
    assert failure.value is error
    assert calls == [1] and retried == [] and no_wait == []


def test_integrity_failure_is_never_retried(builder, no_wait):
    calls = []

    def operation(attempt):
        calls.append(attempt)
        raise builder.BuildError("source/RPM checksum mismatch")

    with pytest.raises(builder.BuildError, match="checksum"):
        builder.retry_transport(operation, label=URL)
    assert calls == [1] and no_wait == []


def test_exhaustion_raises_last_transient_error_after_bounded_attempts(
    builder, no_wait
):
    calls, retried = [], []
    errors = [ConnectionResetError(f"reset {n}") for n in range(1, 4)]

    def operation(attempt):
        calls.append(attempt)
        raise errors[attempt - 1]

    with pytest.raises(ConnectionResetError) as failure:
        builder.retry_transport(
            operation, label=URL, on_retry=lambda attempt, _e: retried.append(attempt)
        )
    assert failure.value is errors[2]
    assert calls == [1, 2, 3] and retried == [1, 2] and no_wait == [1.0, 2.0]


def test_attempt_count_is_caller_controlled(builder, no_wait):
    calls = []

    def operation(attempt):
        calls.append(attempt)
        raise TimeoutError("timed out")

    with pytest.raises(TimeoutError):
        builder.retry_transport(operation, label=URL, attempts=5)
    assert calls == [1, 2, 3, 4, 5] and len(no_wait) == 4


def test_single_attempt_means_no_retry(builder, no_wait):
    calls = []

    def operation(attempt):
        calls.append(attempt)
        raise TimeoutError("timed out")

    with pytest.raises(TimeoutError):
        builder.retry_transport(operation, label=URL, attempts=1)
    assert calls == [1] and no_wait == []


def test_zero_attempts_is_rejected(builder):
    with pytest.raises(builder.BuildError):
        builder.retry_transport(lambda _a: None, label=URL, attempts=0)


def test_backoff_has_bounded_positive_jitter(builder, monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)

    def operation(attempt):
        raise TimeoutError("timed out")

    with pytest.raises(TimeoutError):
        builder.retry_transport(operation, label=URL)
    assert len(waits) == 2
    for attempt, wait in enumerate(waits, 1):
        base = builder.FETCH_BACKOFF_SECONDS * attempt
        assert base <= wait <= base + builder.FETCH_JITTER_SECONDS


def test_retried_http_error_is_closed_before_the_next_attempt(builder, no_wait):
    closed = []

    class Recorded(HTTPError):
        def close(self):
            closed.append(self.code)

    def operation(attempt):
        if attempt == 1:
            raise Recorded(URL, 503, "unavailable", {}, None)
        return "ok"

    assert builder.retry_transport(operation, label=URL) == "ok"
    assert closed == [503]


def test_last_transient_http_error_is_closed_before_it_is_re_raised(
    builder, no_wait
):
    closed = []

    class Recorded(HTTPError):
        def close(self):
            closed.append(self.code)

    errors = [Recorded(URL, 503, "unavailable", {}, None) for _ in range(3)]

    def operation(attempt):
        raise errors[attempt - 1]

    with pytest.raises(HTTPError) as failure:
        builder.retry_transport(operation, label=URL)
    assert failure.value is errors[2]
    # Every attempt's response is closed, including the one re-raised.
    assert closed == [503, 503, 503]
