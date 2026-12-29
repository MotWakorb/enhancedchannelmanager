"""Channels router logs never carry raw exception text
(enhancedchannelmanager-3hob5).

After #1050 and #1047, ``routers/channels.py`` still had 23
``logger.exception(...)`` calls and 16 log lines passing a bare exception.
A Dispatcharr error can quote a provider URL with credentials, and its
``__cause__`` can carry more. ``logger.exception`` appends the original,
unscrubbed traceback to the console, ring and persistent logs. Each site now
logs ``redact_exception(e)`` (the whole chain, scrubbed, as a normal
argument) where it kept a traceback, and ``redact_log_diagnostic(str(e))``
for message text, following ``docs/security/credential-error-boundaries.md``.

Each exception carries a registered credential and an unregistered
credential URL, in both the exception and its cause.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from log_utils import register_sensitive_values
from tests.security._exception_text_ast import Module

REGISTERED = "Reg1steredSecret-3hob5-9f2a"
CAUSE_REGISTERED = "Reg1steredCause-3hob5-41dd"
UNREGISTERED_URL = (
    "http://u3hob5:p3hob5pw@prov-3hob5.invalid/live/xc3hob5user/xc3hob5pass/7.ts"
    "?password=q3hob5pw"
)
CAUSE_URL = "rtmp://c3hob5:c3hob5pw@cause-3hob5.invalid/app?token=t3hob5tok"
SECRETS = (
    REGISTERED, CAUSE_REGISTERED, "p3hob5pw", "xc3hob5user", "xc3hob5pass",
    "q3hob5pw", "c3hob5pw", "t3hob5tok", "prov-3hob5.invalid", "cause-3hob5.invalid",
)

register_sensitive_values(REGISTERED, CAUSE_REGISTERED)


def _error() -> Exception:
    try:
        try:
            raise ValueError(f"cause-marker {CAUSE_REGISTERED} {CAUSE_URL}")
        except ValueError as cause:
            raise RuntimeError(f"outer-marker {REGISTERED} {UNREGISTERED_URL}") from cause
    except RuntimeError as error:
        return error


class _FailingClient:
    """Every client coroutine raises the chained error."""

    def __getattr__(self, name):
        return AsyncMock(side_effect=_error())


def _channels_records(caplog) -> list:
    return [r for r in caplog.records if r.name == "routers.channels"]


def _assert_scrubbed_chain(caplog, prefix: str) -> None:
    records = _channels_records(caplog)
    matching = [r for r in records if r.getMessage().startswith(prefix)]
    assert matching, [r.getMessage()[:120] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        # No raw traceback rides alongside the scrubbed one.
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    message = matching[0].getMessage()
    # The diagnostic survives, including the cause.
    assert "Traceback" in message
    assert "outer-marker" in message and "cause-marker" in message


ROUTES = [
    ("get", "/api/channels", None, "[CHANNELS] Failed to retrieve channels"),
    ("get", "/api/channels/logos", None, "[CHANNELS-LOGO] Failed to fetch logos"),
    ("get", "/api/channels/logos/5", None, "[CHANNELS-LOGO] Failed to fetch logo id=5"),
    ("patch", "/api/channels/logos/5", {"name": "x"}, "[CHANNELS-LOGO] Failed to update logo id=5"),
    ("delete", "/api/channels/logos/5", None, "[CHANNELS-LOGO] Failed to delete logo id=5"),
    ("get", "/api/channels/export-csv", None, "[CHANNELS-CSV] CSV export failed"),
    ("get", "/api/channels/5", None, "[CHANNELS] Failed to fetch channel id=5"),
    ("get", "/api/channels/5/streams", None, "[CHANNELS] Failed to fetch streams for channel id=5"),
    ("get", "/api/channels/5/normalize-preview", None, "[CHANNELS] Failed normalize-preview for id=5"),
    ("delete", "/api/channels/5", None, "[CHANNELS] Failed to delete channel 5"),
    ("post", "/api/channels/5/add-stream", {"stream_id": 9}, "[CHANNELS] Failed to add stream 9 to channel 5"),
    ("post", "/api/channels/5/add-streams", {"stream_ids": [9]}, "[CHANNELS] Failed to add streams to channel 5"),
    ("post", "/api/channels/5/remove-stream", {"stream_id": 9}, "[CHANNELS] Failed to remove stream 9 from channel 5"),
    ("post", "/api/channels/find-duplicates", {}, "[CHANNELS] find-duplicates failed"),
    ("post", "/api/channels/clear-auto-created", {"group_ids": [1]}, "[CHANNELS] Failed to clear auto_created flags"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "prefix"), ROUTES,
                         ids=[f"{m} {p}" for m, p, _, _ in ROUTES])
async def test_route_failure_logs_a_scrubbed_chain(async_client, caplog, method, path, body, prefix):
    kwargs = {"json": body} if body is not None else {}
    with patch("routers.channels.get_client", return_value=_FailingClient()), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.request(method.upper(), path, **kwargs)

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_scrubbed_chain(caplog, prefix)


@pytest.mark.asyncio
async def test_clear_auto_created_per_channel_failure_is_scrubbed(async_client, caplog):
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={
        "results": [{"id": 7, "name": "Seven", "channel_group_id": 1, "auto_created": True}],
        "next": None,
    })
    client.update_channel = AsyncMock(side_effect=_error())
    with patch("routers.channels.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.post("/api/channels/clear-auto-created", json={"group_ids": [1]})

    assert response.status_code == 200, response.text
    records = _channels_records(caplog)
    failure = [r for r in records if "Failed to clear auto_created flag from channel 7" in r.getMessage()]
    assert len(failure) == 1
    assert "outer-marker" in failure[0].getMessage()
    for record in records:
        for secret in SECRETS:
            assert secret not in record.getMessage()


F88Y3_INTERNAL_HOST = "dispatcharr-f88y3.internal"
F88Y3_XC_USER = "synthetic-xc-user-f88y3-77c1"
F88Y3_XC_PASS = "synthetic-xc-pass-f88y3-0b9e"
F88Y3_STREAM_URL = f"http://prov-f88y3.invalid:8080/live/{F88Y3_XC_USER}/{F88Y3_XC_PASS}/5.ts"
F88Y3_SECRETS = SECRETS + (F88Y3_INTERNAL_HOST, F88Y3_XC_USER, F88Y3_XC_PASS, "prov-f88y3.invalid")


async def _real_update_channel_error(status: int, body) -> Exception:
    """The exception the real client's ``update_channel`` raises on ``status``."""
    import httpx

    from config import DispatcharrSettings
    from dispatcharr_client import DispatcharrClient

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    client = DispatcharrClient(DispatcharrSettings(
        url=f"http://{F88Y3_INTERNAL_HOST}:9191", auth_method="api_key",
        api_key="test-only-f88y3-api-key-5e21",
    ))
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await client.update_channel(7, {"auto_created": False})
    except Exception as exc:  # noqa: BLE001 - the exception is the fixture
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError("update_channel did not raise")


@pytest.mark.asyncio
async def test_clear_auto_created_failed_channel_errors_are_safe(async_client, caplog):
    """``failed_channels[].error`` never echoes ``str(e)``
    (enhancedchannelmanager-f88y3.1).

    It was httpx text naming the internal Dispatcharr URL, which can quote a
    raw Dispatcharr body with provider credentials. A Dispatcharr status now
    gets the ``upstream_error_detail`` mapping; anything else a fixed message.
    """
    rejected = await _real_update_channel_error(400, {
        "name": ["This field is required."],
        "streams": [f"Invalid stream {F88Y3_STREAM_URL}"],
    })
    server_error = await _real_update_channel_error(500, f"<html>{F88Y3_STREAM_URL}</html>")
    assert F88Y3_INTERNAL_HOST in str(rejected) and F88Y3_INTERNAL_HOST in str(server_error)
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={
        "results": [
            {"id": cid, "name": f"C{cid}", "channel_group_id": 1, "auto_created": True}
            for cid in (7, 8, 9)
        ],
        "next": None,
    })
    client.update_channel = AsyncMock(side_effect=[rejected, server_error, _error()])
    with patch("routers.channels.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.post("/api/channels/clear-auto-created", json={"group_ids": [1]})

    assert response.status_code == 200, response.text
    for secret in F88Y3_SECRETS:
        assert secret not in response.text, f"{secret!r} leaked: {response.text[:400]!r}"
    errors = {entry["id"]: entry["error"] for entry in response.json()["failed_channels"]}
    assert errors == {
        7: "Failed to clear auto_created flag: Dispatcharr rejected the request (HTTP 400): "
           "name: This field is required. streams: Invalid stream [URL omitted]",
        8: "Failed to clear auto_created flag: Dispatcharr returned an error (HTTP 500).",
        9: "Failed to clear auto_created flag; see the server log for details.",
    }
    # The log keeps the diagnostic, scrubbed, with the cause chain.
    records = _channels_records(caplog)
    logged = [r.getMessage() for r in records if "Failed to clear auto_created flag from channel 9" in r.getMessage()]
    assert len(logged) == 1
    assert "Traceback" in logged[0] and "cause-marker" in logged[0]
    for record in records:
        for secret in F88Y3_SECRETS:
            assert secret not in record.getMessage()


def test_journal_flush_failure_logs_a_scrubbed_chain(caplog):
    from routers.channels import flush_journal_rows_on_exit

    def flush():
        raise _error()

    with caplog.at_level("DEBUG", logger="routers.channels"):
        flush_journal_rows_on_exit(flush, log_tag="CHANNELS", context="a test", unwinding=True)

    _assert_scrubbed_chain(caplog, "[CHANNELS] Journal flush failed while leaving a test")


@pytest.mark.asyncio
async def test_csv_preview_parse_error_is_scrubbed(async_client, caplog):
    from csv_handler import CSVParseError

    with patch("routers.channels.parse_csv", side_effect=CSVParseError(f"bad row {UNREGISTERED_URL} {REGISTERED}")), \
            caplog.at_level("DEBUG", logger="routers.channels"):
        response = await async_client.post("/api/channels/preview-csv", json={"content": "x"})

    assert response.status_code == 200
    records = [r for r in _channels_records(caplog) if "CSV parse error" in r.getMessage()]
    assert len(records) == 1
    assert "bad row" in records[0].getMessage()
    for secret in SECRETS:
        assert secret not in records[0].getMessage()


def _raw_exception_log_calls(source: str) -> list[str]:
    """Logger calls that pass an exception raw: ``.exception``, ``exc_info``,
    an exception expression as a bare argument, or exception text rendered in
    any argument (``str()``/``repr()``, an f-string, ``%``, ``.format``).

    Receivers are any logger (``logger``-ish names, ``self._log``, a name
    assigned from ``logging.getLogger(...)``, the call itself); exception
    expressions include ``e.args``, ``e.__cause__``, a name re-bound from
    ``e`` and ``sys.exc_info()[1]`` (see ``_exception_text_ast``, widened by
    the f88y3.5 security review and by f88y3.13). f88y3.13 also reports an
    exception WRAPPED in a container argument (``[e]``, ``extra={"e": e}``)
    and a TEXT name (``msg = str(e)``) logged later."""
    module = Module(source)
    offenders = []
    for node in ast.walk(module.tree):
        if not module.is_logger_call(node):
            continue
        if node.func.attr == "exception":
            offenders.append(f"{node.lineno}: {ast.unparse(node.func)}")
        if any(kw.arg == "exc_info" for kw in node.keywords):
            offenders.append(f"{node.lineno}: exc_info")
        bound = module.bound_at(node)
        # Every positional argument, the message included: ``logger.error(e)``
        # logs the exception's text as surely as ``logger.error("%s", e)``
        # (f88y3.12 security review). Likewise the ``msg=`` keyword, and any
        # other keyword (``extra=e``) but ``exc_info``, reported above.
        for arg in node.args:
            if module.is_exception_expr(arg, bound):
                offenders.append(f"{node.lineno}: bare {ast.unparse(arg)}")
        keywords = [kw for kw in node.keywords if kw.arg != "exc_info"]
        for kw in keywords:
            if module.is_exception_expr(kw.value, bound):
                offenders.append(f"{node.lineno}: {kw.arg}={ast.unparse(kw.value)}")
        values = [*node.args, *(kw.value for kw in keywords)]
        # ``for_log``: a stored-text marker does not excuse a log line
        # (enhancedchannelmanager-f88y3.18, S8-7).
        for value in values:
            for _lineno, label in module.unsafe_renderings(value, for_log=True):
                offenders.append(f"{node.lineno}: {label}")
        for value in values:
            for wrapped in module.wrapped_exceptions(value, bound):
                offenders.append(f"{node.lineno}: wrapped {ast.unparse(wrapped)}")
        for value in values:
            for name in module.text_name_uses(value, for_log=True):
                offenders.append(f"{node.lineno}: text {name}")
    return offenders


def test_guard_detects_raw_exception_logging():
    """The instrument bites on each shape it claims to find."""
    sample = (
        "try:\n    pass\nexcept Exception as e:\n"
        "    logger.exception('x %s', e)\n"
        "    logger.warning('x %s', e)\n"
        "    logger.error('x %s', str(e))\n"
        "    logger.error('x', exc_info=True)\n"
        "    logger.error('x %s', redact_exception(e))\n"
    )
    assert _raw_exception_log_calls(sample) == [
        "4: logger.exception", "4: bare e", "5: bare e", "6: str(e)", "7: exc_info",
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # The f88y3.5 security review's probe shapes (probe_guard.py).
        ("logger.error('x %s' % e)", ["4: % e"]),
        ("logger.error('x {}'.format(e))", ["4: format(e)"]),
        ("logger.error('x %s', e.args)", ["4: bare e.args"]),
        ("logger.error('x %s', e.__cause__)", ["4: bare e.__cause__"]),
        ("logger.error('x %s', e.__context__)", ["4: bare e.__context__"]),
        ("logger.error(f'x {e}')", ["4: f-string {e}"]),
        ("self.logger.warning('x %s', e)", ["4: bare e"]),
        ("log.warning('x %s', e)", ["4: bare e"]),
        ("logging.exception(f'x {e}')", ["4: logging.exception", "4: f-string {e}"]),
        ("err = e\n    logger.error('x %s', err)", ["5: bare err"]),
        ("logger.error('x %s', traceback.format_exc())", ["4: traceback.format_exc()"]),
        # The f88y3.12 security review: the exception as the message itself.
        ("logger.error(e)", ["4: bare e"]),
        ("logger.error(msg=e)", ["4: msg=e"]),
        ("logger.warning(e.args)", ["4: bare e.args"]),
        # Approved shapes stay quiet.
        ("logger.error('x %s', redact_log_diagnostic('%s' % e))", []),
        ("log.warning('x %s', type(e).__name__)", []),
    ],
    ids=[
        "percent", "format", "args", "cause", "context", "fstring", "self_logger",
        "log_alias", "logging_exception_fstr", "rebind", "traceback",
        "first_arg", "msg_kw", "first_arg_args", "ok_redacted",
        "ok_type_name",
    ],
)
def test_guard_detects_each_widened_shape(body, expected):
    sample = f"try:\n    pass\nexcept Exception as e:\n    {body}\n"
    assert _raw_exception_log_calls(sample) == expected


_HANDLER = "try:\n    pass\nexcept Exception as e:\n"
_BARE_HANDLER = "try:\n    pass\nexcept Exception:\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Exception text bound to a variable first, then logged.
        (_HANDLER + "    msg = str(e)\n    logger.error('x %s', msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = f'failed {e}'\n    logger.error(msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = repr(e)\n    logger.warning('x %s', msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = 'x %s' % e\n    logger.error(msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = 'x: ' + str(e)[:200]\n    logger.error(msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = str(e)\n    logger.error(f'failed: {msg}')\n", ["5: text msg"]),
        (_HANDLER + "    msg = str(e)\n    line = f'failed: {msg}'\n    logger.error(line)\n",
         ["6: text line"]),
        (_HANDLER + "    msg: str = str(e)\n    logger.error(msg)\n", ["5: text msg"]),
        (_HANDLER + "    msg = 'failed'\n    msg += str(e)\n    logger.error(msg)\n", ["6: text msg"]),
        (_HANDLER + "    tb_text = traceback.format_exc()\n    logger.error(tb_text)\n",
         ["5: text tb_text"]),
        # An exception wrapped in list, dict or tuple log arguments.
        (_HANDLER + "    logger.error('x %s', [e])\n", ["4: wrapped e"]),
        (_HANDLER + "    logger.error('x %s', {'error': e})\n", ["4: wrapped e"]),
        (_HANDLER + "    logger.error('x %s', (1, e))\n", ["4: wrapped e"]),
        (_HANDLER + "    logger.error('x', extra={'error': e})\n", ["4: wrapped e"]),
        (_HANDLER + "    ctx = {'error': e}\n    logger.error('x %s', ctx)\n", ["5: text ctx"]),
        # sys.exc_info()[1] and sys.exception().
        (_BARE_HANDLER + "    logger.error('x %s', sys.exc_info()[1])\n",
         ["4: bare sys.exc_info()[1]"]),
        (_BARE_HANDLER + "    logger.error(f'x {sys.exc_info()[1]}')\n",
         ["4: f-string {sys.exc_info()[1]}"]),
        (_BARE_HANDLER + "    err = sys.exc_info()[1]\n    logger.error('x %s', err)\n",
         ["5: bare err"]),
        (_BARE_HANDLER + "    _, err, _ = sys.exc_info()\n    logger.error('x %s', err)\n",
         ["5: bare err"]),
        (_BARE_HANDLER + "    logger.error('x %s', sys.exception())\n",
         ["4: bare sys.exception()"]),
        (_BARE_HANDLER + "    logger.error('x %s', str(sys.exc_info()[1]))\n",
         ["4: str(sys.exc_info()[1])"]),
        # traceback renderers, including aliased imports.
        ("import traceback as tb\n" + _BARE_HANDLER
         + "    logger.error('x %s', tb.format_exc())\n", ["5: traceback.format_exc()"]),
        ("from traceback import format_exc\n" + _BARE_HANDLER
         + "    logger.error(format_exc())\n", ["5: traceback.format_exc()"]),
        ("from traceback import format_exception as fmt\n" + _HANDLER
         + "    logger.error(''.join(fmt(e)))\n", ["5: traceback.format_exception()"]),
        # exc_info / .exception on other receivers.
        (_HANDLER + "    logger.critical('x', exc_info=e)\n", ["4: exc_info"]),
        (_HANDLER + "    audit_logger.exception('x')\n", ["4: audit_logger.exception"]),
        # Any logger variable name, or a logging.getLogger(...) call.
        (_HANDLER + "    audit_logger.error('x %s', e)\n", ["4: bare e"]),
        (_HANDLER + "    _LOG.warning('x %s', e)\n", ["4: bare e"]),
        (_HANDLER + "    LOGGER.error('x %s', e)\n", ["4: bare e"]),
        (_HANDLER + "    self._log.error('x %s', e)\n", ["4: bare e"]),
        (_HANDLER + "    logging.getLogger(__name__).error('x %s', e)\n", ["4: bare e"]),
        ("audit = logging.getLogger('audit')\n" + _HANDLER + "    audit.error('x %s', e)\n",
         ["5: bare e"]),
        ("class A:\n    def __init__(self):\n        self.out = logging.getLogger('a')\n\n"
         "    def run(self):\n        try:\n            pass\n        except Exception as e:\n"
         "            self.out.error('x %s', e)\n", ["9: bare e"]),
        ("import logging as lg\n" + _HANDLER + "    lg.error('x %s', e)\n", ["5: bare e"]),
        # Approved shapes stay quiet.
        (_HANDLER + "    msg = redact_exception_text(e)\n    logger.error('x %s', msg)\n", []),
        (_HANDLER + "    msg = str(e)\n    logger.error('x %s', redact_log_diagnostic(msg))\n", []),
        (_HANDLER + "    logger.error('x %s', [type(e).__name__])\n", []),
        (_BARE_HANDLER + "    logger.error('x %s', sys.exc_info()[0].__name__)\n", []),
        (_HANDLER + "    catalog.error('x %s', e)\n", []),
    ],
    ids=[
        "text_str", "text_fstring", "text_repr", "text_percent", "text_concat_slice",
        "text_into_fstring", "text_chained", "text_annotated", "text_augassign",
        "text_traceback", "wrap_list", "wrap_dict", "wrap_tuple", "wrap_extra",
        "wrap_bound_dict", "exc_info_1", "exc_info_1_fstring", "exc_info_rebind",
        "exc_info_unpack", "sys_exception", "exc_info_str", "tb_alias",
        "tb_from_import", "tb_from_import_alias", "exc_info_exception",
        "other_name_exception", "name_audit_logger", "name_LOG", "name_LOGGER",
        "name_self_log", "getlogger_call", "getlogger_bound", "getlogger_self_attr",
        "logging_alias", "ok_redacted_text", "ok_redacted_name", "ok_wrapped_type",
        "ok_exc_info_type", "ok_not_a_logger",
    ],
)
def test_guard_detects_f88y3_13_shapes(source, expected):
    """The f88y3.13 widening: text bound first, wrapped arguments,
    ``sys.exc_info()``, aliased traceback renderers and any logger name."""
    assert _raw_exception_log_calls(source) == expected


_GATHER = "async def f():\n    tail = await asyncio.gather(*xs, return_exceptions=True)\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Results of gather(..., return_exceptions=True) can be exceptions.
        (_GATHER + "    for p, r in zip(pages, tail):\n        logger.warning('x %s', r)\n",
         ["4: bare r"]),
        (_GATHER + "    for r in tail:\n        logger.warning('x %s', r)\n", ["4: bare r"]),
        (_GATHER + "    for i, r in enumerate(tail):\n        logger.warning('x %s', r)\n",
         ["4: bare r"]),
        (_GATHER + "    logger.warning('x %s', tail[0])\n", ["3: bare tail[0]"]),
        (_GATHER + "    logger.warning('x %s', tail)\n", ["3: bare tail"]),
        ("async def f():\n    tail = await asyncio.gather(*xs)\n"
         "    for r in tail:\n        logger.warning('x %s', r)\n", []),
        # task.exception() / fut.exception() return the exception.
        ("logger.error('x %s', task.exception())\n", ["1: bare task.exception()"]),
        ("err = fut.exception()\nlogger.error('x %s', err)\n", ["2: bare err"]),
        ("logger.error('x %s', redact_exception_text(task.exception()))\n", []),
        (_GATHER + "    for r in tail:\n        logger.warning('x %s', redact_exception_text(r))\n",
         []),
        # A logger's own .exception() call is not an exception value.
        ("logger.exception('x')\n", ["1: logger.exception"]),
        # The done-callback shape (stream_prober.py): a conditional binding is
        # the exception itself, and its type name is not its text.
        ("error = None if task.cancelled() else task.exception()\n"
         "logger.error('x %s', error)\n", ["2: bare error"]),
        ("error = None if task.cancelled() else task.exception()\n"
         "logger.error('x (%s)', type(error).__name__)\n", []),
        ("msg = str(e_text)\nlogger.error('x %s', msg)\n", []),
    ],
    ids=[
        "gather_zip", "gather_iter", "gather_enumerate", "gather_subscript",
        "gather_whole", "ok_gather_without_return_exceptions", "task_exception",
        "fut_exception_rebind", "ok_task_exception_redacted", "ok_gather_redacted",
        "logger_exception_not_a_value", "conditional_task_exception",
        "ok_conditional_task_exception_type_name", "ok_unbound_name",
    ],
)
def test_guard_detects_gather_and_task_exception_results(source, expected):
    """Review item S7-2: exceptions that never pass through an ``except``."""
    assert _raw_exception_log_calls(source) == expected


def test_no_channels_router_log_passes_a_raw_exception():
    source = (Path(__file__).resolve().parents[2] / "routers" / "channels.py").read_text()
    assert _raw_exception_log_calls(source) == []
